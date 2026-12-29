#!/usr/bin/env python3
"""Invisible Computers local render server for Home Assistant.

Alternates a shared-calendar page and a weather page on an Invisible e-paper
display, using Home Assistant calendar and weather entities as data sources.

Protocol: https://github.com/Invisible-Computers/local-render-server
  GET /render  -> full 1-bit buffer, or an empty body if nothing changed
  GET /ack     -> device confirms the buffer reached the panel
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import io
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import numpy as np

import demo
import ha
import render

log = logging.getLogger("server")

DISPLAYS = {"7_5_inch": (800, 480), "10_2_inch": (960, 640)}
FORCE_REFRESH_SECONDS = 20 * 3600      # the display wants a full refresh at least daily

DEFAULTS = {
    "calendars": [],                    # [] = use every calendar entity in Home Assistant
    "weather_entity": "weather.forecast_home",
    "weather_fallback_entity": "",      # used when weather_entity has no data (e.g. API outage)
    "display_model": "7_5_inch",
    "page_minutes": 10,
    "clock_24h": False,
    "week_starts_monday": False,
    "agenda_days": 7,
    "calendar_refresh_minutes": 15,
    "weather_refresh_minutes": 30,
    "lists": [],                        # [{entity_id: todo.x, title: "...", title_entity: sensor.y}]; [] = no lists page
                                        # title_entity: an entity whose state is the column title (falls back to title)
    "lists_refresh_minutes": 5,
    "todo_entity": "",                  # to-do entity shown on the calendar page ("" = none)
    "todo_title": "To do",
    "recipe_url": "",                   # pinned-recipe endpoint of the CSA Recipes add-on ("" = feature off)
    # Trip page: while trip_pin_entity is "on", a full-screen page of trip_list_entity's open items stays up (like a
    # pinned recipe). trip_title_entity's state is the page title and its `trip` attribute the right-hand label.
    "trip_pin_entity": "",
    "trip_list_entity": "",
    "trip_title_entity": "",
    "ha_url": "",
    "ha_token": "",
}


def load_options(path: str | None) -> dict:
    opts = dict(DEFAULTS)
    if path and os.path.exists(path):
        with open(path) as f:
            opts.update({k: v for k, v in json.load(f).items() if v is not None})
    return opts


def pack(img, display: str) -> bytes:
    """1-bit image -> raw e-paper buffer (see the protocol README)."""
    px = np.array(img.convert("L")) > 127            # True = white
    if display == "10_2_inch":
        px = px[::-1]                                # flip top-to-bottom
    return np.packbits(px.reshape(-1)[::-1]).tobytes()


def assign_tags(defs: list[dict]) -> None:
    """Give every calendar a unique one-character tag."""
    used: set[str] = set()
    for d in defs:
        want = (d.get("tag") or "").strip()[:1].upper()
        if want and want not in used:
            d["tag"] = want
        else:
            d["tag"] = ""
        used.add(d["tag"]) if d["tag"] else None
    for d in defs:
        if d["tag"]:
            continue
        name = d.get("name") or d["entity_id"].split(".", 1)[-1]
        pool = [ch.upper() for ch in name if ch.isalnum()] + list("ABCDEFGHJKLMNPQRSTUVWXYZ123456789")
        d["tag"] = next(ch for ch in pool if ch not in used)
        used.add(d["tag"])


class Data:
    """Holds the latest calendar/weather data and refreshes it in the background."""

    def __init__(self, opts: dict, client: ha.HA | None, demo_mode: bool):
        self.opts, self.ha, self.demo = opts, client, demo_mode
        self.tz = ZoneInfo(os.environ.get("TZ") or "UTC")
        self.location = ""
        self.cal_defs: list[dict] = []
        self.cal_events: dict[str, list[ha.Event]] = {}
        self.weather: ha.Weather | None = None
        self.lists: dict[str, list[str]] = {}
        self.list_titles: dict[str, str] = {}   # column titles read from each list's title_entity
        self.recipe: dict | None = None
        self.trip: dict | None = None            # {"title", "trip", "items": [(group, text)]} while pinned
        self.core_version = ""
        self.versions: dict[str, str] = {}      # Home Assistant OS / Supervisor, for the update-triggered tests
        self.configured = False
        self.lock = threading.Lock()

    # -- setup -----------------------------------------------------------
    def configure(self) -> None:
        if self.demo:
            self.tz = ZoneInfo(os.environ.get("TZ") or "America/Los_Angeles")
            self.cal_defs = [{"entity_id": f"demo.{n.lower()}", "tag": t, "name": n} for t, n in demo.LEGEND]
            self.location = "Home"
            self.configured = True
            return
        cfg = self.ha.config()
        self.core_version = cfg.get("version", "")
        self.tz = ZoneInfo(cfg.get("time_zone") or "UTC")
        self.location = cfg.get("location_name", "")
        defs = [dict(c) for c in self.opts["calendars"]]
        try:
            found = {c["entity_id"]: c.get("name") for c in self.ha.calendars()}
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            found = {}          # HA has no calendar integration loaded yet
        log.info("Calendar entities in Home Assistant: %s", ", ".join(found) or "(none)")
        if not defs:
            defs = [{"entity_id": eid, "name": name} for eid, name in found.items()]
        for d in defs:
            d.setdefault("name", found.get(d["entity_id"]) or d["entity_id"])
            d["name"] = d.get("name") or found.get(d["entity_id"]) or d["entity_id"]
        assign_tags(defs)
        self.cal_defs = defs
        self.configured = True
        log.info("Using calendars: %s", ", ".join(f"{d['tag']}={d['entity_id']}" for d in defs))

    # -- refresh ---------------------------------------------------------
    def refresh_core_version(self) -> None:
        if self.demo:
            return
        try:
            self.core_version = self.ha.config().get("version", self.core_version)
        except Exception as exc:
            log.warning("Couldn't read the Home Assistant version: %s", exc)
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return
        for name, path in (("os", "/os/info"), ("supervisor", "/supervisor/info")):
            try:
                req = urllib.request.Request("http://supervisor" + path, headers={"Authorization": f"Bearer {token}"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    self.versions[name] = str(json.load(r)["data"]["version"])
            except Exception as exc:
                log.warning("Couldn't read the %s version: %s", name, exc)

    def refresh_calendars(self) -> None:
        if self.demo:
            now = dt.datetime.now(self.tz)
            with self.lock:
                self.cal_events = {"demo": demo.events(now)}
            return
        now = dt.datetime.now(self.tz)
        start = dt.datetime.combine(now.date(), dt.time(0), self.tz)
        end = start + dt.timedelta(days=45)
        for d in self.cal_defs:
            try:
                raw = self.ha.calendar_events(d["entity_id"], start, end)
                evs = ha.parse_events(raw, d["tag"], self.tz)
                with self.lock:
                    self.cal_events[d["entity_id"]] = evs
            except Exception as exc:
                log.warning("Calendar %s failed (keeping previous data): %s", d["entity_id"], exc)

    def refresh_weather(self) -> None:
        now = dt.datetime.now(self.tz)
        if self.demo:
            with self.lock:
                self.weather = demo.weather(now)
            return
        primary = self.opts["weather_entity"]
        for eid in (primary, self.opts["weather_fallback_entity"]):
            if not eid:
                continue
            try:
                wx = ha.fetch_weather(self.ha, eid, self.tz, now)
            except Exception as exc:
                log.warning("Weather %s failed (keeping previous data): %s", eid, exc)
                continue
            if wx.current is None or not (wx.hours or wx.days):
                log.warning("Weather %s has no usable forecast", eid)
                continue
            if eid != primary:
                log.warning("Using fallback weather entity %s", eid)
            with self.lock:
                self.weather = wx
            return

    def refresh_recipe(self) -> None:
        if self.demo:
            with self.lock:
                self.recipe = demo.recipe() if os.environ.get("DEMO_RECIPE") else None
            return
        try:
            with urllib.request.urlopen(self.opts["recipe_url"], timeout=10) as r:
                recipe = json.load(r).get("recipe")
        except Exception as exc:
            log.warning("Pinned recipe fetch failed (keeping previous): %s", exc)
            return
        with self.lock:
            if (recipe or {}).get("title") != (self.recipe or {}).get("title"):
                log.info("pinned recipe: %s", recipe["title"] if recipe else "(none)")
            self.recipe = recipe

    def health(self) -> dict:
        """What the periodic test routine checks: is each data source loaded, and which HA version are we talking to."""
        with self.lock:
            out = {"core_version": self.core_version, "versions": dict(self.versions), "configured": self.configured,
                   "calendar_events": None if not self.cal_events else sum(len(v) for v in self.cal_events.values()),
                   "weather": None if self.weather is None else {"hours": len(self.weather.hours), "days": len(self.weather.days)},
                   "lists": {k: len(v) for k, v in self.lists.items()}}
        return out

    def refresh_trip(self) -> None:
        o = self.opts
        if self.demo:
            with self.lock:
                self.trip = demo.trip() if os.environ.get("DEMO_TRIP") else None
            return
        try:
            pinned = self.ha.state(o["trip_pin_entity"]).get("state") == "on"
            trip = None
            if pinned:
                items = self.ha.todo_items_full(o["trip_list_entity"])
                title, label = "Trip", ""
                if o["trip_title_entity"]:
                    t = self.ha.state(o["trip_title_entity"])
                    title = t.get("state") or title
                    label = str((t.get("attributes") or {}).get("trip") or "")
                trip = {"title": title, "trip": label, "items": items}
        except Exception as exc:
            log.warning("Trip page refresh failed (keeping previous): %s", exc)
            return
        with self.lock:
            if bool(trip) != bool(self.trip):
                log.info("trip page: %s", f"{trip['title']} ({len(trip['items'])} items)" if trip else "off")
            self.trip = trip

    def pinned_trip(self) -> dict | None:
        with self.lock:
            return self.trip

    def pinned_recipe(self) -> dict | None:
        with self.lock:
            return self.recipe

    def refresh_lists(self) -> None:
        if self.demo:
            with self.lock:
                self.lists = {f"demo.{t}": items for t, items in demo.LISTS}
            return
        for eid in self.list_entities():
            te = next((d.get("title_entity") for d in self.opts["lists"] if d["entity_id"] == eid), None)
            if te:
                try:
                    title = str(self.ha.state(te).get("state") or "")
                    with self.lock:
                        self.list_titles[eid] = "" if title in ("unknown", "unavailable") else title
                except Exception as exc:
                    log.warning("List title %s failed (keeping previous): %s", te, exc)
            try:
                items = self.ha.todo_items(eid)
                with self.lock:
                    changed = self.lists.get(eid) != items
                    self.lists[eid] = items
                if changed:
                    log.info("list %s: %d open items (%s)", eid, len(items), ", ".join(items[:3]))
            except Exception as exc:
                log.warning("List %s failed (keeping previous data): %s", eid, exc)

    def list_entities(self) -> list[str]:
        ids = [d["entity_id"] for d in self.opts["lists"]]
        if self.opts["todo_entity"] and self.opts["todo_entity"] not in ids:
            ids.append(self.opts["todo_entity"])
        return ids

    def todo(self) -> list[str] | None:
        with self.lock:
            return self.lists.get(self.opts["todo_entity"])

    def list_columns(self) -> list[tuple[str, list[str] | None]]:
        with self.lock:
            return [(self.list_titles.get(d["entity_id"]) or d.get("title") or d["entity_id"], self.lists.get(d["entity_id"]))
                    for d in self.opts["lists"]]

    def events(self) -> list[ha.Event] | None:
        with self.lock:
            if not self.cal_events:
                return None
            return ha.merge_events([e for evs in self.cal_events.values() for e in evs])

    def legend(self) -> list[tuple[str, str]]:
        return [(d["tag"], d["name"]) for d in self.cal_defs]

    def run(self) -> None:
        """Background loop; also retries configuration while HA is still starting."""
        last_cal = last_wx = last_lists = last_recipe = last_trip = 0.0
        while True:
            try:
                if not self.configured:
                    self.configure()
                now = time.time()
                cal_every = self.opts["calendar_refresh_minutes"] * 60
                wx_every = self.opts["weather_refresh_minutes"] * 60
                if now - last_cal >= cal_every:
                    self.refresh_core_version()
                    self.refresh_calendars()
                    # nothing fetched yet -> retry in 30 s instead of waiting a full interval
                    last_cal = now if self.events() is not None else now - cal_every + 30
                if now - last_wx >= wx_every:
                    self.refresh_weather()
                    last_wx = now if self.weather is not None else now - wx_every + 30
                if self.opts["recipe_url"] and now - last_recipe >= 60:
                    self.refresh_recipe()
                    last_recipe = now
                if self.opts["trip_pin_entity"] and now - last_trip >= 60:
                    self.refresh_trip()
                    last_trip = now
                if self.list_entities() and now - last_lists >= self.opts["lists_refresh_minutes"] * 60:
                    self.refresh_lists()
                    last_lists = now
            except Exception as exc:
                log.warning("Home Assistant not ready yet: %s", exc)
            time.sleep(15)


class Frames:
    """Chooses the page for the current time and renders it."""

    def __init__(self, opts: dict, data: Data):
        self.opts, self.data = opts, data
        self.W, self.H = DISPLAYS[opts["display_model"]]
        self.pages = ["calendar", "weather"] + (["lists"] if opts["lists"] else [])

    def page_at(self, now: dt.datetime) -> str:
        if self.data.pinned_recipe():           # a pinned recipe stays up until it is deselected
            return "recipe"
        if self.data.pinned_trip():             # the trip page stays up until it is switched off in HA
            return "trip"
        slot = int(now.timestamp() // (self.opts["page_minutes"] * 60))
        return self.pages[slot % len(self.pages)]

    def render(self, page: str, now: dt.datetime):
        o = self.opts
        with self.data.lock:
            wx = self.data.weather
        if page == "calendar":
            return render.calendar_page(self.W, self.H, now, self.data.events(), self.data.todo(),
                                        todo_title=o["todo_title"], clock24=o["clock_24h"], week_starts_monday=o["week_starts_monday"],
                                        agenda_days=o["agenda_days"], wx=wx)
        if page == "recipe":
            return render.recipe_page(self.W, self.H, self.data.pinned_recipe() or {})
        if page == "trip":
            return render.trip_page(self.W, self.H, self.data.pinned_trip() or {})
        if page == "lists":
            return render.lists_page(self.W, self.H, now, self.data.list_columns(), wx)
        return render.weather_page(self.W, self.H, now, wx, self.data.location, clock24=o["clock_24h"])


class Handler(BaseHTTPRequestHandler):
    frames: Frames
    state: dict
    state_lock = threading.Lock()

    def log_message(self, fmt, *args):      # one line per request, with the sender's IP
        log.info("request from %s: %s", self.client_address[0], fmt % args)

    def _send(self, code=200, body=b"", ctype="application/octet-stream", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        now = dt.datetime.now(self.frames.data.tz)

        if url.path == "/render":
            page = self.frames.page_at(now)
            buf = pack(self.frames.render(page, now), self.frames.opts["display_model"])
            digest = hashlib.sha1(buf).hexdigest()
            headers = {}
            temp = q.get("measured-temperature", [None])[0]
            if temp is not None:
                try:
                    headers["Temperature-To-Assume"] = str(round(float(temp)))
                except ValueError:
                    pass
            with self.state_lock:
                fresh = (self.state["confirmed"] == digest
                         and time.time() - self.state["confirmed_at"] < FORCE_REFRESH_SECONDS)
                if fresh:
                    log.info("render %-8s unchanged", page)
                    return self._send(200, b"", headers=headers)
                self.state["pending"] = digest
            log.info("render %-8s sending %d bytes", page, len(buf))
            return self._send(200, buf, headers=headers)

        if url.path == "/health":
            return self._send(200, json.dumps(self.frames.data.health()).encode(), "application/json")

        if url.path == "/refresh-recipe":       # the CSA Recipes add-on calls this right after (un)pinning
            if self.frames.opts["recipe_url"]:
                self.frames.data.refresh_recipe()
            return self._send(200, b"ok", "text/plain")

        if url.path == "/ack":
            with self.state_lock:
                if self.state["pending"]:
                    self.state.update(confirmed=self.state["pending"], confirmed_at=time.time(), pending=None)
            log.info("ack      %s", q.get("software-version", ["?"])[0])
            return self._send(200, b"ok", "text/plain")

        if url.path.startswith("/preview/") and url.path.endswith(".png"):
            page = url.path[len("/preview/"):-4]
            if page in self.frames.pages or (page == "recipe" and self.frames.data.pinned_recipe()) \
                    or (page == "trip" and self.frames.data.pinned_trip()):
                buf = io.BytesIO()
                self.frames.render(page, now).convert("L").save(buf, "PNG")
                return self._send(200, buf.getvalue(), "image/png")

        if url.path == "/":
            body = ("<!doctype html><title>Invisible display</title><body style='font-family:sans-serif'>"
                    "<h2>Invisible display</h2><p>Point the display at this server's base URL.</p>"
                    + "".join(f"<h3>{html.escape(p)}</h3><img src='preview/{p}.png' style='border:1px solid #888'>"
                              for p in self.frames.pages)).encode()
            return self._send(200, body, "text/html")

        self._send(404, b"not found", "text/plain")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--options", default="/data/options.json" if os.path.exists("/data/options.json") else "options.json",
                    help="JSON options file (Home Assistant add-on options)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--demo", action="store_true", help="use synthetic data, no Home Assistant needed")
    ap.add_argument("--preview", metavar="DIR", help="write PNGs of both pages to DIR and exit")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    opts = load_options(args.options)
    if opts["display_model"] not in DISPLAYS:
        raise SystemExit(f"display_model must be one of {sorted(DISPLAYS)}")
    if args.demo and not opts["lists"]:
        opts["lists"] = [{"entity_id": f"demo.{t}", "title": t} for t, _ in demo.LISTS[1:]]
        opts["todo_entity"] = f"demo.{demo.LISTS[0][0]}"

    client = None
    if not args.demo:
        token = os.environ.get("SUPERVISOR_TOKEN")
        if token:
            client = ha.HA("http://supervisor/core", token)
        else:
            url = opts["ha_url"] or os.environ.get("HA_URL", "")
            token = opts["ha_token"] or os.environ.get("HA_TOKEN", "")
            if not (url and token):
                raise SystemExit("Not running as an add-on: set ha_url and ha_token (a long-lived access token), "
                                 "or use --demo.")
            client = ha.HA(url, token)

    data = Data(opts, client, args.demo)
    frames = Frames(opts, data)

    if args.preview:
        os.makedirs(args.preview, exist_ok=True)
        data.configure()
        data.refresh_calendars()
        data.refresh_weather()
        if data.list_entities():
            data.refresh_lists()
        if opts["trip_pin_entity"] or args.demo:
            data.refresh_trip()
        now = dt.datetime.now(data.tz)
        for page in frames.pages + (["trip"] if data.pinned_trip() else []):
            frames.render(page, now).convert("L").save(os.path.join(args.preview, f"{page}.png"))
            print("wrote", os.path.join(args.preview, f"{page}.png"))
        return

    threading.Thread(target=data.run, daemon=True).start()
    Handler.frames = frames
    Handler.state = {"pending": None, "confirmed": None, "confirmed_at": 0.0}
    srv = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    log.info("Serving %s display on port %d (pages alternate every %d min)",
             opts["display_model"], args.port, opts["page_minutes"])
    srv.serve_forever()


if __name__ == "__main__":
    main()
