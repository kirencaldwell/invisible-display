#!/usr/bin/env python3
"""Recipes: owns the recipe shown on the e-ink display.

Paste a messy recipe, a link to one, or upload a PDF or photo of one -> Claude (on the mini PC, through the CSA helper service) formats it -> pin it to the display.
Other add-ons (CSA Recipes) send their recipes here to be pinned, so there is one place that says what's on screen.
State lives in /data/state.json: {pinned, pinned_at, saved: [recipe, ...], ratings: [...], to_rate: [title, ...]}.
Each recipe has a kind (see KINDS) for grouping; recipes saved before kinds existed are sorted by Claude in the
background (helper /classify). A recipe can carry a planned date (planned, with cal_uid/cal_entity of its calendar
event); once that date has passed the date is cleared (the event stays) and the recipe is asked about under
"How was it?". When a recipe leaves the display (another one is pinned, or it is removed) it is queued to ask "How was it?".

  GET  /              web UI (relative links, works behind Home Assistant ingress)
  GET  /api/state     {pinned, saved}
  POST /api/format    {text | url | file (base64 PDF or image), name, show}
                                     format it, save it, optionally pin it (text that is only a link counts as a url;
                                     the helper fetches links and reads files)
  POST /api/pin       {recipe} pin (and save) a recipe | {index} pin saved recipe N | {index: null} unpin
  POST /api/delete    {index}        remove a saved recipe (unpins it if it was showing)
  POST /api/rate      {title, rating: love|ok|no, note}  rate a recipe after eating it | {title, skip: true} didn't make it
  POST /api/kind      {title, kind}  set what kind of dish a recipe is (main, soup, dessert, ...)
  POST /api/plan      {title, date: "YYYY-MM-DD" | null}  plan when to make a recipe (adds it to calendar_entity, if
                                     set) or clear the plan (removes the calendar event)
  GET  /api/tastes    {ratings: [...]} newest first, read by CSA Recipes so its plans learn what the household likes
  GET  /pinned.json   {recipe: {...} | null}, polled by the display add-on
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

try:
    import websocket          # py3-websocket-client, for deleting calendar events
except ImportError:           # local runs without it can still do everything else
    websocket = None
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("recipes")
DEFAULTS = {"helper_url": "", "helper_token": "", "display_url": "", "csa_url": "", "calendar_entity": ""}
HA_URL = "http://supervisor/core" if os.environ.get("SUPERVISOR_TOKEN") else os.environ.get("HA_URL", "").rstrip("/")
HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HA_TOKEN", "")
PLAN_KEYS = ("planned", "cal_uid", "cal_entity")
MAX_SAVED = 30
MAX_RATINGS = 200
MAX_TO_RATE = 5
RATINGS = ("love", "ok", "no")
KINDS = ("main", "soup", "salad", "side", "breakfast", "snack", "dessert", "baking", "drink", "sauce")
MAX_FILE = 15_000_000
URL_ONLY = re.compile(r"^https?://\S+$", re.I)


class UserError(Exception):
    pass


def load_options(path: str | None) -> dict:
    opts = dict(DEFAULTS)
    if path and os.path.exists(path):
        with open(path) as f:
            opts.update({k: v for k, v in json.load(f).items() if v is not None})
    return opts


def helper(opts: dict, path: str, body: bytes, ctype: str):
    """Call the CSA helper on the mini PC, which runs Claude Code with the fixed prompts."""
    if not opts["helper_url"] or not opts["helper_token"]:
        raise UserError("Set helper_url and helper_token in the add-on options.")
    req = urllib.request.Request(opts["helper_url"].rstrip("/") + path, data=body, headers={
        "Authorization": f"Bearer {opts['helper_token']}", "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        log.warning("helper error %s: %s", exc.code, detail)
        try:
            msg = json.loads(detail).get("error", "")
        except ValueError:
            msg = ""
        raise UserError(f"The mini PC helper failed ({exc.code}): {msg or 'check the helper token'}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UserError("Couldn't reach the helper on the mini PC. Is it on, and is helper_url right?") from exc


def clean_recipe(r: dict) -> dict | None:
    try:
        rec = {"title": str(r["title"]).strip(), "servings": r.get("servings"), "minutes": r.get("minutes"),
               "ingredients": [{"item": str(i["item"]).strip(), "from_box": bool(i.get("from_box"))} for i in r["ingredients"]],
               "steps": [str(s).strip() for s in r["steps"]]}
        if r.get("source"):
            rec["source"] = str(r["source"]).strip()[:500]
        if str(r.get("kind", "")).strip().lower() in KINDS:
            rec["kind"] = str(r["kind"]).strip().lower()
    except (KeyError, TypeError):
        return None
    return rec if rec["title"] and rec["ingredients"] and rec["steps"] else None


def opts_url(opts: dict, key: str) -> str:
    return (opts.get(key) or "http://invalid.invalid").rstrip("/")


def csa_items(opts: dict) -> list[dict]:
    """The current CSA box contents (best effort), so the formatter can mark which ingredients came from the box."""
    if not opts["csa_url"]:
        return []
    try:
        with urllib.request.urlopen(opts["csa_url"].rstrip("/") + "/api/state", timeout=5) as r:
            return json.load(r).get("items", [])
    except Exception:
        return []


def poke_display(opts: dict) -> None:
    """Tell the display add-on to re-read the pinned recipe now instead of at its next poll."""
    if not opts["display_url"]:
        return
    try:
        urllib.request.urlopen(opts["display_url"].rstrip("/") + "/refresh-recipe", timeout=5).read()
    except Exception as exc:
        log.warning("Couldn't notify the display (it will pick the change up within a minute): %s", exc)


class State:
    def __init__(self, path: str):
        self.path, self.lock = path, threading.Lock()
        self.data = {"pinned": None, "pinned_at": None, "saved": [], "ratings": [], "to_rate": []}
        if os.path.exists(path):
            try:
                with open(path) as f:
                    self.data.update(json.load(f))
            except (OSError, ValueError):
                log.warning("Ignoring unreadable %s", path)

    def update(self, fn) -> dict:
        with self.lock:
            fn(self.data)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f)
            os.replace(tmp, self.path)
            return json.loads(json.dumps(self.data))

    def snapshot(self) -> dict:
        with self.lock:
            return json.loads(json.dumps(self.data))


def save_recipe(d: dict, recipe: dict) -> None:
    old = next((r for r in d["saved"] if r["title"] == recipe["title"]), None)
    if old:                                   # keep what we know about it: its plan, and its kind if the new copy has none
        recipe = {**{k: old[k] for k in PLAN_KEYS if k in old}, **recipe}
        if "kind" not in recipe and "kind" in old:
            recipe["kind"] = old["kind"]
    d["saved"] = [recipe] + [r for r in d["saved"] if r["title"] != recipe["title"]][:MAX_SAVED - 1]


def set_kind(d: dict, title: str, kind: str) -> None:
    for r in d["saved"] + ([d["pinned"]] if d["pinned"] else []):
        if r["title"] == title:
            r["kind"] = kind


def classify_missing(opts: dict, state: "State") -> None:
    """Ask Claude (through the helper) to sort saved recipes that have no kind yet. Runs in the background."""
    todo = [r for r in state.snapshot()["saved"] if r.get("kind") not in KINDS]
    if not todo or not opts["helper_url"] or not opts["helper_token"]:
        return
    try:
        body = {"recipes": [{"title": r["title"], "ingredients": key_ingredients(r)} for r in todo]}
        kinds = helper(opts, "/classify", json.dumps(body).encode(), "application/json")["kinds"]
    except Exception as exc:
        log.warning("Couldn't sort recipes by kind (will retry on next start or new recipe): %s", exc)
        return

    def apply(d):
        for r, k in zip(todo, kinds):
            if k in KINDS and not any(x.get("kind") in KINDS for x in d["saved"] if x["title"] == r["title"]):
                set_kind(d, r["title"], k)
    state.update(apply)
    log.info("Sorted %d recipes by kind", sum(k in KINDS for k in kinds))


# ---- calendar ---------------------------------------------------------------------------------------------------

_tz = None


def local_tz():
    """Home Assistant's time zone, so "has the date passed" matches the house, not the container."""
    global _tz
    if _tz is None:
        try:
            _tz = ZoneInfo(ha("/api/config")["time_zone"])
        except Exception:
            return None                       # try again next time; fall back to the container's clock
    return _tz


def today() -> date:
    return datetime.now(local_tz()).date()


def ha(path: str, body: dict | None = None):
    if not HA_TOKEN:
        raise UserError("This add-on can't reach Home Assistant (no API token).")
    req = urllib.request.Request(HA_URL + path, data=None if body is None else json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        raise UserError(f"Home Assistant said no ({exc.code}): {exc.read().decode('utf-8', 'replace')[:200]}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UserError("Couldn't reach Home Assistant.") from exc


def ha_ws(msg: dict) -> None:
    if websocket is None:
        raise UserError("Can't remove calendar events here (no websocket library).")
    url = HA_URL.replace("http", "ws", 1) + ("/websocket" if os.environ.get("SUPERVISOR_TOKEN") else "/api/websocket")
    ws = websocket.create_connection(url, timeout=20)
    try:
        ws.recv()
        ws.send(json.dumps({"type": "auth", "access_token": HA_TOKEN}))
        if json.loads(ws.recv()).get("type") != "auth_ok":
            raise UserError("Home Assistant refused this add-on's token.")
        ws.send(json.dumps({"id": 1, **msg}))
        while True:
            out = json.loads(ws.recv())
            if out.get("id") == 1:
                break
    finally:
        ws.close()
    if not out.get("success"):
        raise UserError(f"Home Assistant couldn't do that: {out.get('error', {}).get('message', out)}")


def event_summary(recipe: dict) -> str:
    return f"🍽️ {recipe['title']}"


def event_description(recipe: dict) -> str:
    lines = ["Ingredients:"] + [f"- {i['item']}" for i in recipe["ingredients"]]
    lines += ["", "Steps:"] + [f"{n}. {s}" for n, s in enumerate(recipe["steps"], 1)]
    if recipe.get("source"):
        lines += ["", f"From {recipe['source']}"]
    return "\n".join(lines)


def cal_add(entity: str, recipe: dict, day: date) -> str | None:
    """Add an all-day event; returns its uid (looked up afterwards, the service doesn't return it) or None."""
    nxt = day + timedelta(days=1)
    ha("/api/services/calendar/create_event", {"entity_id": entity, "summary": event_summary(recipe),
                                               "description": event_description(recipe),
                                               "start_date": day.isoformat(), "end_date": nxt.isoformat()})
    for attempt in range(3):
        try:
            events = ha(f"/api/calendars/{entity}?start={day.isoformat()}T00:00:00&end={nxt.isoformat()}T00:00:00")
            uid = next((e.get("uid") for e in events if e.get("summary") == event_summary(recipe) and e.get("uid")), None)
            if uid:
                return uid
        except UserError:
            pass
        time.sleep(1 + attempt)
    log.warning("Added %s to %s but couldn't find its event id; it can't be removed automatically", recipe["title"], entity)
    return None


def cal_remove(entity: str | None, uid: str | None) -> None:
    if entity and uid:
        ha_ws({"type": "calendar/event/delete", "entity_id": entity, "uid": uid})


def recipe_copies(d: dict, title: str) -> list[dict]:
    return [r for r in d["saved"] + ([d["pinned"]] if d["pinned"] else []) if r["title"] == title]


def set_plan(d: dict, title: str, plan: dict) -> None:
    for r in recipe_copies(d, title):
        for k in PLAN_KEYS:
            r.pop(k, None)
        r.update(plan)


def expire_plans(d: dict) -> bool:
    """Clear planned dates that have passed (the calendar event stays) and ask how the meal was."""
    day, changed = today().isoformat(), False
    for r in d["saved"] + ([d["pinned"]] if d["pinned"] else []):
        when = r.get("planned")
        if when and when < day:
            for k in PLAN_KEYS:
                r.pop(k, None)
            changed = True
            rated = next((x for x in d["ratings"] if x["title"] == r["title"]), None)
            if not (rated and rated["at"][:10] >= when) and r["title"] not in d["to_rate"]:
                d["to_rate"] = ([r["title"]] + d["to_rate"])[:MAX_TO_RATE]
    return changed


def has_expired(snap: dict) -> bool:
    day = today().isoformat()
    return any(r.get("planned") and r["planned"] < day for r in snap["saved"])


def expire_loop(state: "State") -> None:
    while True:
        try:
            if has_expired(state.snapshot()):
                state.update(expire_plans)
        except Exception:
            log.exception("Couldn't clear past dates")
        time.sleep(1800)


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def age_hours(stamp: str) -> float:
    try:
        return (time.time() - time.mktime(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))) / 3600
    except (TypeError, ValueError):
        return 0.0


def set_pinned(d: dict, new: dict | None) -> None:
    """Change what is on the display; the recipe that leaves it is queued to be rated."""
    old = d.get("pinned")
    if old and (not new or new["title"] != old["title"]):
        d["to_rate"] = [old["title"]] + [t for t in d["to_rate"] if t != old["title"]][:MAX_TO_RATE - 1]
    if not new or not old or new["title"] != old["title"]:
        d["pinned_at"] = now() if new else None
    d["pinned"] = new


def key_ingredients(recipe: dict | None) -> list[str]:
    return [i["item"] for i in (recipe or {}).get("ingredients", [])][:10]


def rate(d: dict, req: dict) -> None:
    title = str(req.get("title", "")).strip()
    if not title:
        raise UserError("Which recipe?")
    rating = req.get("rating")
    if not req.get("skip") and rating not in RATINGS:
        raise UserError("Pick Loved it, Fine or Not again.")
    asked = title in d["to_rate"]
    d["to_rate"] = [t for t in d["to_rate"] if t != title]
    if req.get("skip"):
        return
    recipe = next((r for r in d["saved"] if r["title"] == title), None) or (
        d["pinned"] if d["pinned"] and d["pinned"]["title"] == title else None)
    prev = next((r for r in d["ratings"] if r["title"] == title), None)
    entry = {"title": title, "rating": rating, "note": str(req.get("note", "")).strip()[:300], "at": now(),
             "times": (prev["times"] + (1 if asked or age_hours(prev["at"]) > 12 else 0)) if prev else 1,
             "ingredients": key_ingredients(recipe) or (prev or {}).get("ingredients", [])}
    if recipe and recipe.get("source"):
        entry["source"] = recipe["source"]
    d["ratings"] = [entry] + [r for r in d["ratings"] if r["title"] != title][:MAX_RATINGS - 1]


PAGE = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")).read()


class Handler(BaseHTTPRequestHandler):
    state: State
    opts: dict

    def log_message(self, fmt, *args):
        log.info("request from %s: %s", self.client_address[0], fmt % args)

    def _send(self, code: int, body: bytes, ctype: str = "application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        if isinstance(obj, dict) and "saved" in obj:
            obj = self._with_cal(obj)
        self._send(code, json.dumps(obj).encode())

    def _classify_later(self) -> None:
        if any(r.get("kind") not in KINDS for r in self.state.snapshot()["saved"]):
            threading.Thread(target=classify_missing, args=(self.opts, self.state), daemon=True).start()

    def _with_cal(self, snap: dict) -> dict:
        return {**snap, "calendar": self.opts["calendar_entity"], "today": today().isoformat()}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE.encode(), "text/html")
        if path == "/health":
            ok = {}
            for name, url in (("helper_ok", opts_url(self.opts, "helper_url") + "/health"),
                              ("display_ok", opts_url(self.opts, "display_url") + "/health")):
                try:
                    with urllib.request.urlopen(url, timeout=5) as resp:
                        ok[name] = resp.status == 200
                except Exception:
                    ok[name] = False
            return self._json(ok)
        if path == "/api/state":
            snap = self.state.snapshot()
            if has_expired(snap):
                snap = self.state.update(expire_plans)
            return self._json(snap)
        if path == "/api/tastes":
            return self._json({"ratings": self.state.snapshot()["ratings"]})
        if path == "/pinned.json":
            return self._json({"recipe": self.state.snapshot()["pinned"]})
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if path == "/api/format":
                text = str(req.get("text", "")).strip()
                body = {"items": csa_items(self.opts)}
                if req.get("file"):
                    try:
                        size = len(base64.b64decode(req["file"], validate=True))
                    except (binascii.Error, ValueError):
                        raise UserError("That file didn't upload properly. Try again.")
                    if size > MAX_FILE:
                        raise UserError("That file is too big (15 MB at most).")
                    body["file"], source = req["file"], str(req.get("name") or "uploaded file")
                elif URL_ONLY.match(text) or req.get("url"):
                    body["url"] = source = str(req.get("url") or text).strip()
                elif len(text) >= 20:
                    body["text"], source = text, ""
                else:
                    raise UserError("Paste a recipe or a link, or choose a PDF or photo first.")
                out = helper(self.opts, "/format", json.dumps(body).encode(), "application/json")
                if source:
                    out["recipe"]["source"] = source
                recipe = clean_recipe(out["recipe"])
                if not recipe:
                    raise UserError("Couldn't find a recipe in that text.")
                recipe.setdefault("kind", "main")

                def apply(d):
                    save_recipe(d, recipe)
                    if req.get("show"):
                        set_pinned(d, d["saved"][0])
                result = self.state.update(apply)
                if req.get("show"):
                    poke_display(self.opts)
                self._classify_later()
                return self._json(result)
            if path == "/api/pin":
                if isinstance(req.get("recipe"), dict):
                    recipe = clean_recipe(req["recipe"])
                    if not recipe:
                        raise UserError("That recipe needs a title, ingredients and steps.")
                    new = recipe
                elif req.get("index") is None:
                    new = None
                else:
                    saved = self.state.snapshot()["saved"]
                    idx = req["index"]
                    if not (isinstance(idx, int) and 0 <= idx < len(saved)):
                        raise UserError("No such recipe.")
                    new = saved[idx]

                def apply(d):
                    if new:
                        save_recipe(d, new)
                    set_pinned(d, d["saved"][0] if new else None)
                result = self.state.update(apply)
                poke_display(self.opts)
                self._classify_later()
                return self._json(result)
            if path == "/api/delete":
                idx = req.get("index")
                saved = self.state.snapshot()["saved"]
                if not (isinstance(idx, int) and 0 <= idx < len(saved)):
                    raise UserError("No such recipe.")
                gone = saved[idx]["title"]
                if saved[idx].get("planned"):
                    try:
                        cal_remove(saved[idx].get("cal_entity"), saved[idx].get("cal_uid"))
                    except UserError as exc:
                        log.warning("Couldn't remove the calendar event for %s: %s", gone, exc)

                def apply(d):
                    d["saved"].pop(idx)
                    if d["pinned"] and d["pinned"]["title"] == gone:
                        d["pinned"], d["pinned_at"] = None, None
                    d["to_rate"] = [t for t in d["to_rate"] if t != gone]
                was_pinned = (self.state.snapshot()["pinned"] or {}).get("title") == gone
                result = self.state.update(apply)
                if was_pinned:
                    poke_display(self.opts)
                return self._json(result)
            if path == "/api/plan":
                title = str(req.get("title", ""))
                snap = self.state.snapshot()
                recipe = next((r for r in snap["saved"] if r["title"] == title), None)
                if not recipe:
                    raise UserError("No such recipe.")
                day = None
                if req.get("date"):
                    try:
                        day = date.fromisoformat(str(req["date"]))
                    except ValueError:
                        raise UserError("That isn't a date.")
                    if day < today():
                        raise UserError("That date has already passed.")
                if (day.isoformat() if day else None) == recipe.get("planned"):
                    return self._json(snap)
                entity, plan = self.opts["calendar_entity"], {}
                if day:
                    plan = {"planned": day.isoformat()}
                    if entity:
                        uid = cal_add(entity, recipe, day)
                        plan.update({"cal_entity": entity, **({"cal_uid": uid} if uid else {})})
                try:
                    cal_remove(recipe.get("cal_entity"), recipe.get("cal_uid"))
                except UserError as exc:
                    log.warning("Couldn't remove the old calendar event for %s: %s", title, exc)
                return self._json(self.state.update(lambda d: set_plan(d, title, plan)))
            if path == "/api/kind":
                if req.get("kind") not in KINDS:
                    raise UserError("Unknown kind of dish.")
                return self._json(self.state.update(lambda d: set_kind(d, str(req.get("title", "")), req["kind"])))
            if path == "/api/rate":
                return self._json(self.state.update(lambda d: rate(d, req)))
        except UserError as exc:
            return self._json({"error": str(exc)}, 400)
        except Exception as exc:
            log.exception("request failed")
            return self._json({"error": f"Something went wrong: {exc}"}, 500)
        self._send(404, b"not found", "text/plain")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--options", default="/data/options.json" if os.path.exists("/data/options.json") else "options.json")
    ap.add_argument("--data", default="/data" if os.path.isdir("/data") else ".data")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    os.makedirs(args.data, exist_ok=True)
    Handler.opts = load_options(args.options)
    Handler.state = State(os.path.join(args.data, "state.json"))
    threading.Thread(target=expire_loop, args=(Handler.state,), daemon=True).start()
    threading.Thread(target=classify_missing, args=(Handler.opts, Handler.state), daemon=True).start()
    log.info("Serving on port %d (helper token %s)", args.port, "set" if Handler.opts["helper_token"] else "NOT set")
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
