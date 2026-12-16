#!/usr/bin/env python3
"""CSA Recipes: photo of a CSA delivery letter -> ingredient list -> recipe ideas -> one sent to the Recipes add-on for the e-ink display.

Reading the letter and writing recipes is done by Claude Code on the mini PC, through the CSA helper service
(csa_helper/). Plans take the household's ratings of meals they cooked (from the Recipes add-on) into account. State lives in /data/state.json.

  GET  /              web UI (works behind Home Assistant ingress: all links are relative)
  GET  /api/state     {items, recipes, pinned}   (pinned is read live from the Recipes add-on)
  POST /api/letter    image bytes -> reads the letter, replaces items
  POST /api/items     {items: [...]} user-corrected ingredient list
  POST /api/recipes   generates recipe ideas from the current items
  POST /api/pin       {index: N} send recipe N to the Recipes add-on to show on the display ({index: null} to clear)
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from PIL import Image, ImageOps

log = logging.getLogger("csa")
DEFAULTS = {"todo_entity": "todo.non_costco_list", "recipes_url": "", "helper_url": "", "helper_token": "", "recipe_count": 4, "dietary_notes": ""}

def load_options(path: str | None) -> dict:
    opts = dict(DEFAULTS)
    if path and os.path.exists(path):
        with open(path) as f:
            opts.update({k: v for k, v in json.load(f).items() if v is not None})
    return opts


class UserError(Exception):
    pass


def helper(opts: dict, path: str, body: bytes, ctype: str):
    """Call the CSA helper on the mini PC, which runs Claude Code with the fixed prompts."""
    if not opts["helper_url"] or not opts["helper_token"]:
        raise UserError("Set helper_url and helper_token in the add-on options (Settings → Add-ons → CSA Recipes → Configuration).")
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


def prepare_image(data: bytes) -> bytes:
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except OSError as exc:
        raise UserError("That file doesn't look like a photo.") from exc
    img.thumbnail((1800, 1800))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def read_letter(opts: dict, data: bytes) -> list[dict]:
    items = helper(opts, "/letter", prepare_image(data), "image/jpeg")["items"]
    return [{"name": str(i["name"]).strip(), "quantity": str(i.get("quantity", "")).strip()}
            for i in items if isinstance(i, dict) and str(i.get("name", "")).strip()]


def clean_recipes(raw: list) -> list[dict]:
    out = []
    for r in raw:
        try:
            out.append({
                "title": str(r["title"]).strip(), "kind": str(r.get("kind") or "main"), "servings": r.get("servings"), "minutes": r.get("minutes"),
                "ingredients": [{"item": str(i["item"]).strip(), "from_box": bool(i.get("from_box"))} for i in r["ingredients"]],
                "steps": [str(s).strip() for s in r["steps"]]})
        except (KeyError, TypeError):
            continue
    return out


def make_plan(opts: dict, st: dict, request: str, meals: int, revise: bool = False) -> dict:
    """Plan `meals` dinners plus a supplemental grocery list. With revise, rework around what the user has/removed."""
    body = {"items": st["items"], "meals": meals, "notes": opts["dietary_notes"], "request": request,
            "tastes": tastes(opts)}
    if revise:
        body["have"] = [g["item"] for g in st["grocery"] if g.get("have")] + \
                       [x.strip() for x in st["on_hand"].split(",") if x.strip()]
        body["avoid"] = st["removed"]
        body["keep"] = [r["title"] for r in st["recipes"]]
    out = helper(opts, "/plan", json.dumps(body).encode(), "application/json")
    recipes = clean_recipes(out["recipes"])
    if not recipes:
        raise UserError("No usable recipes came back, please try again.")
    grocery = [{"item": str(g["item"]).strip(), "for": [str(t) for t in g.get("for", [])], "have": False}
               for g in out["grocery"] if isinstance(g, dict) and str(g.get("item", "")).strip()]
    plan = {"recipes": recipes, "grocery": grocery, "removed": st["removed"] if revise else []}
    if revise:                                  # what they have is now baked into the plan; remember it as on hand
        plan["on_hand"] = ", ".join(body["have"])
    return plan


HA_URL = "http://supervisor/core" if os.environ.get("SUPERVISOR_TOKEN") else os.environ.get("HA_URL", "").rstrip("/")
HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN") or os.environ.get("HA_TOKEN", "")


def ha_call(path: str, body: dict):
    req = urllib.request.Request(HA_URL + path, data=None if body is None else json.dumps(body).encode(), headers={
        "Authorization": f"Bearer {HA_TOKEN}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def send_to_todo(opts: dict, grocery: list[dict]) -> dict:
    """Add the items still to buy to a Home Assistant to-do list (e.g. Todoist), skipping ones already on it."""
    entity = opts["todo_entity"]
    if not (entity and HA_TOKEN):
        raise UserError("Set todo_entity in the add-on options to the to-do list that should get the shopping list.")
    want = [g["item"] for g in grocery if not g.get("have")]
    if not want:
        raise UserError("Nothing left to buy: every item is ticked as already had.")
    try:
        resp = ha_call("/api/services/todo/get_items?return_response",
                       {"entity_id": entity, "status": "needs_action"})
        existing = {i["summary"].strip().lower() for i in resp["service_response"][entity]["items"]}
        added = skipped = 0
        for item in want:
            if item.strip().lower() in existing:
                skipped += 1
                continue
            ha_call("/api/services/todo/add_item", {"entity_id": entity, "item": item})
            added += 1
    except urllib.error.URLError as exc:
        raise UserError(f"Couldn't add to {entity}: {exc}") from exc
    return {"added": added, "skipped": skipped, "list": entity}


def recipes_call(opts: dict, path: str, body: dict | None = None):
    """Talk to the Recipes add-on, which owns what is shown on the e-ink display."""
    if not opts["recipes_url"]:
        raise UserError("Set recipes_url in the add-on options (the Recipes add-on).")
    req = urllib.request.Request(opts["recipes_url"].rstrip("/") + path,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read()).get("error", "")
        except ValueError:
            msg = ""
        raise UserError(f"The Recipes add-on said no: {msg or exc.code}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise UserError("Couldn't reach the Recipes add-on. Is it installed and running?") from exc


def tastes(opts: dict) -> list:
    """How the household rated meals they cooked (kept by the Recipes add-on); best effort, so plans still work without it."""
    try:
        return recipes_call(opts, "/api/tastes").get("ratings", [])
    except Exception as exc:
        log.warning("Couldn't read ratings from the Recipes add-on: %s", exc)
        return []


def pinned_recipe(opts: dict):
    try:
        return recipes_call(opts, "/api/state")["pinned"]
    except Exception:
        return None


def health(opts: dict) -> dict:
    """What the periodic test routine checks: can we reach the mini PC helper, the Recipes add-on and the to-do list?"""
    out = {}
    try:
        with urllib.request.urlopen(opts["helper_url"].rstrip("/") + "/health", timeout=5) as r:
            out["helper_ok"] = bool(json.load(r).get("ok"))
    except Exception:
        out["helper_ok"] = False
    try:
        recipes_call(opts, "/api/state")
        out["recipes_ok"] = True
    except Exception:
        out["recipes_ok"] = False
    try:
        out["todo_ok"] = ha_call(f"/api/states/{opts['todo_entity']}", None)["state"] not in ("unavailable", "unknown")
    except Exception:
        out["todo_ok"] = False
    return out


class State:
    def __init__(self, path: str):
        self.path, self.lock = path, threading.Lock()
        self.data = {"items": [], "recipes": [], "request": "", "meals": 5, "grocery": [], "removed": [], "on_hand": ""}
        if os.path.exists(path):
            try:
                with open(path) as f:
                    self.data.update(json.load(f))
            except (OSError, ValueError):
                log.warning("Ignoring unreadable %s", path)
        for old in ("pinned", "custom"):        # these moved to the Recipes add-on
            self.data.pop(old, None)

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)

    def update(self, **kw) -> dict:
        with self.lock:
            self.data.update(kw)
            self.save()
            return dict(self.data)

    def snapshot(self) -> dict:
        with self.lock:
            return dict(self.data)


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
        if isinstance(obj, dict) and "recipes" in obj and "pinned" not in obj:
            obj = {**obj, "pinned": pinned_recipe(self.opts)}
        self._send(code, json.dumps(obj).encode())

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            return self._send(200, PAGE.encode(), "text/html")
        if path == "/health":
            return self._json(health(self.opts))
        if path == "/api/state":
            return self._json({**self.state.snapshot(), "pinned": pinned_recipe(self.opts)})
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            body = self._body()
            if path == "/api/letter":
                items = read_letter(self.opts, body)
                return self._json(self.state.update(items=items, recipes=[]))
            if path == "/api/items":
                items = [{"name": str(i["name"]).strip(), "quantity": str(i.get("quantity", "")).strip()}
                         for i in json.loads(body)["items"] if str(i.get("name", "")).strip()]
                return self._json(self.state.update(items=items))
            if path == "/api/recipes":
                items = self.state.snapshot()["items"]
                if not items:
                    raise UserError("Add some ingredients first.")
                req = json.loads(body) if body else {}
                request = str(req.get("request", "")).strip()[:500]
                meals = max(2, min(7, int(req.get("meals") or 5)))
                plan = make_plan(self.opts, self.state.snapshot(), request, meals)
                return self._json(self.state.update(request=request, meals=meals, on_hand="", **plan))
            if path == "/api/grocery":
                req = json.loads(body)
                grocery = [{"item": str(g["item"]).strip(), "for": [str(t) for t in g.get("for", [])], "have": bool(g.get("have"))}
                           for g in req["grocery"] if str(g.get("item", "")).strip()]
                return self._json(self.state.update(grocery=grocery, removed=[str(x) for x in req.get("removed", [])],
                                                    on_hand=str(req.get("on_hand", ""))[:500]))
            if path == "/api/send-grocery":
                return self._json(send_to_todo(self.opts, self.state.snapshot()["grocery"]))
            if path == "/api/revise":
                req = json.loads(body) if body else {}
                st = self.state.snapshot()
                request = str(req.get("request", st["request"])).strip()[:500]
                plan = make_plan(self.opts, st, request, st["meals"], revise=True)
                return self._json(self.state.update(request=request, **plan))
            if path == "/api/pin":
                idx = json.loads(body).get("index")
                recipes = self.state.snapshot()["recipes"]
                if idx is not None and not (isinstance(idx, int) and 0 <= idx < len(recipes)):
                    raise UserError("No such recipe.")
                out = recipes_call(self.opts, "/api/pin", {"index": None} if idx is None else {"recipe": recipes[idx]})
                return self._json({**self.state.snapshot(), "pinned": out["pinned"]})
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
    log.info("Serving on port %d (helper token %s)", args.port, "set" if Handler.opts["helper_token"] else "NOT set")
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
