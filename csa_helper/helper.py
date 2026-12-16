#!/usr/bin/env python3
"""CSA helper: runs Claude Code with fixed prompts on behalf of the CSA Recipes Home Assistant add-on.

  POST /letter    body = image bytes             -> {"items": [{"name", "quantity"}]}
  POST /recipes   body = {"items": [...], "count": 4, "notes": "", "request": ""}  -> {"recipes": [...]}
  POST /format    body = {"text": "<pasted recipe>" | "url": "https://..." | "file": "<base64 PDF or image>",
                          "items": [{"name"}...]}  -> {"recipe": {...}}
                  A url is fetched here: the page's schema.org Recipe data if it has some (most recipe sites do), else
                  the page's text; a link straight to a PDF or image is handled like an uploaded file.
  POST /plan      body = {"items", "meals", "notes", "request", "have": [...], "avoid": [...], "keep": [titles]}
                                                  -> {"recipes": [...], "grocery": [{"item", "for": [titles]}]}
  GET  /health

Every request needs `Authorization: Bearer <token>` (the token in ~/.csa-helper/token). Claude Code runs headless
(`claude -p`) with only the tools it needs: Read for the letter photo and uploaded recipe files, none otherwise.
"""
from __future__ import annotations

import argparse
import base64
import html
import html.parser
import hmac
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("csa-helper")
CLAUDE = shutil.which("claude") or os.path.expanduser("~/.local/bin/claude")
TIMEOUT = 240
lock = threading.Lock()          # one Claude run at a time

KINDS = ("main", "soup", "salad", "side", "breakfast", "snack", "dessert", "baking", "drink", "sauce")
KIND_RULE = ('"kind" is exactly one of: main (a main dish), soup (soups, stews, chili), salad (salads, including main-dish '
             'salads), side, breakfast, snack (snacks and appetizers), dessert, baking (breads and savoury baking), drink, '
             'sauce (sauces, dressings, condiments, spice mixes).')

LETTER_PROMPT = """Read the image file {path}. It is a photo of the letter that came with a CSA (community supported
agriculture) produce box. List every item that was included in this delivery. Ignore farm news, recipes, prices, dates
and addresses. Reply with ONLY a JSON array and no other text; each element is {{"name": "...", "quantity": "..."}} where
name is the plain ingredient name (e.g. "kale", "carrots", "delicata squash") and quantity is what the letter says
("1 bunch", "2 lb") or "" if not stated. If the image is not a CSA letter or is unreadable, reply with []."""

RECIPE_PROMPT = """A household got a CSA box containing: {items}.
Suggest {n} different dinner recipes that make good use of these ingredients (each should use at least two of them;
across the set, cover as many as possible). Recipes may also use ordinary pantry items or other groceries not in the box.
{notes}Each recipe must be short enough to read on a small e-ink screen: at most 10 ingredients and 8 steps, one sentence per step.
Reply with ONLY a JSON array and no other text, each element:
{{"title": "...", "kind": "main", "servings": 4, "minutes": 35,
  "ingredients": [{{"item": "2 delicata squash", "from_box": true}}, {{"item": "1 tbsp olive oil", "from_box": false}}],
  "steps": ["...", "..."]}}
Set from_box true only for ingredients that come from the CSA box list above. """ + KIND_RULE


PLAN_PROMPT = """A household got a CSA box containing: {items}.
{extra}Plan {n} different dinners for the week that make good use of the box ingredients (cover as many as possible,
vary cuisines and cooking methods, each recipe uses at least two box items). Recipes may also use ordinary pantry staples
and other groceries.
{notes}Each recipe must be short enough to read on a small e-ink screen: at most 10 ingredients and 8 steps, one sentence per step.
Then write the supplemental grocery list: everything the recipes need that is NOT from the box and NOT already on hand,
merged across recipes with combined quantities. Leave out basic staples (salt, pepper, cooking oil, water).
Reply with ONLY a JSON object and no other text:
{{"recipes": [{{"title": "...", "kind": "main", "servings": 4, "minutes": 35,
   "ingredients": [{{"item": "2 delicata squash", "from_box": true}}, {{"item": "1 tbsp olive oil", "from_box": false}}],
   "steps": ["...", "..."]}}],
  "grocery": [{{"item": "2 lb chicken thighs", "for": ["<recipe title>"]}}]}}
Set from_box true only for ingredients that come from the CSA box list. """ + KIND_RULE


FORMAT_RULES = """Extract ONE recipe: if there is an original and an adjusted or scaled version, use the adjusted one.
Keep the amounts exactly as written, don't invent anything, and fix obvious formatting problems.
Make it short enough for a small e-ink screen: at most 10 ingredients (merge optional garnishes into one line) and at most
8 steps, one sentence each, keeping important times and temperatures. Use plain ASCII fractions like 1/2 and ranges like 2-3.
{box}Reply with ONLY a JSON object and no other text:
{{"title": "...", "kind": "main", "servings": 4, "minutes": 35,
  "ingredients": [{{"item": "2 tbsp butter", "from_box": false}}],
  "steps": ["...", "..."]}}
(servings may be text like "3-4"; minutes is total time as a number, estimate it if not stated.)
""" + KIND_RULE.replace("{", "{{").replace("}", "}}") + """
If there is no recipe at all, reply with {{}}."""

FORMAT_PROMPT = """Below is a recipe someone copied from a web page or chat. It may contain junk (menus, ads, tips,
follow-up questions) and may contain several versions.
""" + FORMAT_RULES + """

--- RECIPE TEXT ---
{text}"""

FILE_PROMPT = """Read the file {name}. It should contain a recipe: a PDF (a saved web page, a cookbook scan, a recipe card) or
a photo of one. If it is long, look through it for the recipe; if it holds several recipes, use the first complete one.
""" + FORMAT_RULES


MAX_TASTES = 40
TASTE_WORDS = {"love": "LOVED it", "ok": "it was fine", "no": "NOT AGAIN"}


def taste_notes(tastes) -> str:
    """The household's ratings of meals they cooked, as prompt text, so plans learn what they like."""
    lines = []
    for t in (tastes or [])[:MAX_TASTES]:
        if not isinstance(t, dict) or t.get("rating") not in TASTE_WORDS or not str(t.get("title", "")).strip():
            continue
        line = f"- {str(t['title']).strip()[:120]}: {TASTE_WORDS[t['rating']]}"
        times = t.get("times")
        if isinstance(times, int) and times > 1:
            line += f" (made {times} times)"
        if str(t.get("note", "")).strip():
            line += f'; their note: "{str(t["note"]).strip()[:300]}"'
        ing = [str(i)[:60] for i in (t.get("ingredients") or [])[:8]]
        if ing:
            line += "; ingredients: " + ", ".join(ing)
        lines.append(line)
    if not lines:
        return ""
    return ("How this household rated meals they cooked recently (newest first). Learn their taste from it: lean towards "
            "the cuisines, flavours, effort and techniques they loved, follow their notes, steer away from what they "
            "marked NOT AGAIN (don't suggest those dishes or close variations), and don't simply repeat past dishes "
            "(at most one loved dish may come back, adapted to this box):\n" + "\n".join(lines) + "\n")


CLASSIFY_PROMPT = """Classify each recipe below by the kind of dish it is. """ + KIND_RULE + """
Reply with ONLY a JSON array of the kinds, one per recipe, in the same order, e.g. ["main", "dessert"].

{listing}"""


def classify(req: dict) -> dict:
    items = req["recipes"][:60]
    listing = "\n".join(f"{n + 1}. {str(r.get('title', ''))[:120]} (ingredients: "
                        f"{', '.join(str(i)[:60] for i in (r.get('ingredients') or [])[:10])})"
                        for n, r in enumerate(items))
    with tempfile.TemporaryDirectory(prefix="csa-") as d:
        out = run_claude(CLASSIFY_PROMPT.format(listing=listing), "", d)
    return {"kinds": [k if k in KINDS else None for k in (list(out) + [None] * len(items))[:len(items)]]}


class HelperError(Exception):
    pass


def run_claude(prompt: str, tools: str, cwd: str, kind: str = "array"):
    cmd = [CLAUDE, "-p", prompt, "--output-format", "json", "--tools", tools, "--no-session-persistence"]
    try:
        with lock:
            proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise HelperError("Claude took too long") from exc
    if proc.returncode != 0:
        log.warning("claude exited %s: %s", proc.returncode, proc.stderr[:300] or proc.stdout[:300])
        raise HelperError("Claude Code failed (is it signed in on the mini PC?)")
    try:
        text = json.loads(proc.stdout)["result"]
        pattern = r"\{.*\}" if kind == "object" else r"\[.*\]"
        return json.loads(re.search(pattern, text, re.S).group(0))
    except (ValueError, KeyError, AttributeError) as exc:
        log.warning("unparseable reply: %s", proc.stdout[:500])
        raise HelperError("Couldn't understand Claude's reply") from exc


def read_letter(image: bytes) -> list:
    with tempfile.TemporaryDirectory(prefix="csa-") as d:
        name = "letter.jpg"
        with open(os.path.join(d, name), "wb") as f:
            f.write(image)
        return run_claude(LETTER_PROMPT.format(path=name), "Read", d)


def recipes(items: list, count: int, notes: str, request: str = "", tastes=None) -> list:
    listing = ", ".join(f"{i.get('quantity', '')} {i['name']}".strip() for i in items)
    notes = (f"Dietary notes: {notes}.\n" if notes else "") + taste_notes(tastes)
    if request.strip():
        notes += f"The cook's request for this batch (follow it, e.g. cuisine, effort or style): {request.strip()[:500]}\n"
    with tempfile.TemporaryDirectory(prefix="csa-") as d:
        return run_claude(RECIPE_PROMPT.format(items=listing, n=count, notes=notes), "", d)


MAX_TEXT = 40_000
MAX_FILE = 15_000_000
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


def file_kind(data: bytes) -> str | None:
    """File name extension for a PDF or an image Claude can read, from its first bytes."""
    if data[:5] == b"%PDF-":
        return "pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def check_public(url: str) -> None:
    """Only public http(s) pages: a link must not reach the mini PC or anything else on the home network."""
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HelperError("That doesn't look like a web link (it should start with https://)")
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))}
    except socket.gaierror as exc:
        raise HelperError(f"Couldn't find the site {p.hostname}") from exc
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise HelperError("Only links to public web pages work")


class PublicRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> tuple[str, bytes]:
    """(content type, body) of a public URL."""
    check_public(url)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,image/*;q=0.8,*/*;q=0.5"})
    try:
        with urllib.request.build_opener(PublicRedirects).open(req, timeout=25) as r:
            return r.headers.get_content_type(), r.read(MAX_FILE + 1)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403, 429, 503):
            raise HelperError(f"That site blocked the download ({exc.code}). Copy the recipe text from the page and "
                              "paste it instead, or save the page as a PDF and upload that.") from exc
        raise HelperError(f"The site answered {exc.code} for that link") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise HelperError("Couldn't load that link") from exc


def find_ld_recipe(obj):
    """The first schema.org Recipe in a JSON-LD blob (it may be nested in @graph, a list, or mainEntity)."""
    if isinstance(obj, list):
        for o in obj:
            r = find_ld_recipe(o)
            if r:
                return r
    elif isinstance(obj, dict):
        t = obj.get("@type")
        if "Recipe" in (t if isinstance(t, list) else [t]):
            return obj
        for k in ("@graph", "mainEntity", "itemListElement"):
            if k in obj:
                r = find_ld_recipe(obj[k])
                if r:
                    return r
    return None


def plain(s) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(s)))).strip()


def ld_steps(x) -> list[str]:
    if isinstance(x, str):
        return [plain(x)] if plain(x) else []
    if isinstance(x, list):
        return [s for i in x for s in ld_steps(i)]
    if isinstance(x, dict):
        if "itemListElement" in x:           # HowToSection
            inner = ld_steps(x["itemListElement"])
            return ([f"({plain(x['name'])})"] if x.get("name") else []) + inner
        return ld_steps(x.get("text") or x.get("name") or "")
    return []


def ld_text(r: dict) -> str | None:
    ingredients = [plain(i) for i in (r.get("recipeIngredient") or r.get("ingredients") or []) if plain(i)]
    steps = ld_steps(r.get("recipeInstructions") or [])
    if not ingredients or not steps:
        return None
    y = r.get("recipeYield")
    lines = [f"Title: {plain(r.get('name', ''))}",
             f"Yield: {plain(y[0] if isinstance(y, list) and y else y or '')}",
             f"Total time (ISO 8601): {r.get('totalTime') or r.get('cookTime') or ''}",
             "Ingredients:"] + [f"- {i}" for i in ingredients] + ["Steps:"] + [f"{n}. {s}" for n, s in enumerate(steps, 1)]
    return "\n".join(lines)


class PageText(html.parser.HTMLParser):
    """Visible text of a page, without scripts, menus, headers, footers and forms."""
    SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "form", "aside", "iframe", "template"}
    BLOCK = {"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "ol", "ul"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip, self.ld, self.in_ld = [], 0, [], False

    def handle_starttag(self, tag, attrs):
        if tag == "script" and ("type", "application/ld+json") in [(k, (v or "").lower()) for k, v in attrs]:
            self.in_ld = True
            self.ld.append("")
        if tag in self.SKIP:
            self.skip += 1
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "script":
            self.in_ld = False

    def handle_data(self, data):
        if self.in_ld:
            self.ld[-1] += data
        elif not self.skip:
            self.out.append(data)

    def text(self) -> str:
        lines = (re.sub(r"[ \t\xa0]+", " ", l).strip() for l in "".join(self.out).splitlines())
        return "\n".join(l for l in lines if l)


def page_recipe_text(body: bytes, charset_hint: str = "utf-8") -> str:
    doc = body.decode(charset_hint, "replace")
    p = PageText()
    p.feed(doc)
    for blob in p.ld:
        try:
            r = find_ld_recipe(json.loads(blob))
        except ValueError:
            continue
        if r and (t := ld_text(r)):
            log.info("using the page's schema.org recipe data")
            return t
    log.info("no schema.org recipe data; using the page text")
    return p.text()


def format_text(text: str, box: str) -> dict:
    text = text.strip()[:MAX_TEXT]
    if len(text) < 20:
        raise HelperError("That's too short to be a recipe")
    with tempfile.TemporaryDirectory(prefix="csa-") as d:
        return run_claude(FORMAT_PROMPT.format(box=box, text=text), "", d, kind="object")


def format_file(data: bytes, box: str) -> dict:
    if len(data) > MAX_FILE:
        raise HelperError("That file is too big (15 MB at most)")
    ext = file_kind(data)
    if not ext:
        raise HelperError("Upload a PDF or a photo (JPEG, PNG or WebP)")
    with tempfile.TemporaryDirectory(prefix="csa-") as d:
        name = f"recipe.{ext}"
        with open(os.path.join(d, name), "wb") as f:
            f.write(data)
        return run_claude(FILE_PROMPT.format(name=name, box=box), "Read", d, kind="object")


def format_recipe(req: dict) -> dict:
    box = ""
    if req.get("items"):
        box = ("These items came in the household's CSA box; set from_box true for ingredients that are one of them: "
               + ", ".join(i["name"] for i in req["items"]) + ".\n")
    if req.get("file"):
        out = format_file(base64.b64decode(req["file"]), box)
    elif req.get("url"):
        ctype, body = fetch(str(req["url"]).strip())
        if len(body) > MAX_FILE:
            raise HelperError("That page is too big")
        out = format_file(body, box) if file_kind(body) else format_text(page_recipe_text(body), box)
    else:
        out = format_text(str(req.get("text", "")), box)
    if not out.get("title") or not out.get("ingredients") or not out.get("steps"):
        raise HelperError("Couldn't find a recipe there")
    return {"recipe": out}


def plan(req: dict) -> dict:
    items = req["items"]
    listing = ", ".join(f"{i.get('quantity', '')} {i['name']}".strip() for i in items)
    extra = ""
    if req.get("have"):
        extra += "Also already on hand (treat as available, do not put on the grocery list): " + "; ".join(req["have"]) + ".\n"
    if req.get("avoid"):
        extra += "The household does NOT want to buy or use: " + "; ".join(req["avoid"]) + ". Do not use these.\n"
    notes = (f"Dietary notes: {req['notes']}.\n" if req.get("notes") else "") + taste_notes(req.get("tastes"))
    if str(req.get("request", "")).strip():
        notes += f"The cook's request (follow it, e.g. cuisine, effort or style): {str(req['request']).strip()[:500]}\n"
    if req.get("keep"):
        notes += ("Keep these existing recipes unchanged where they still work without the avoided items, and replace only "
                  "the ones that don't: " + "; ".join(req["keep"]) + ".\n")
    prompt = PLAN_PROMPT.format(items=listing, extra=extra, n=int(req.get("meals", 5)), notes=notes)
    with tempfile.TemporaryDirectory(prefix="csa-") as d:
        out = run_claude(prompt, "", d, kind="object")
    if not isinstance(out.get("recipes"), list) or not isinstance(out.get("grocery"), list):
        raise HelperError("Claude's plan was missing recipes or a grocery list")
    return out


class Handler(BaseHTTPRequestHandler):
    token: str

    def log_message(self, fmt, *args):
        log.info("%s: %s", self.client_address[0], fmt % args)

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self) -> bool:
        got = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        return hmac.compare_digest(got.encode(), self.token.encode())

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"ok": True})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._authed():
            return self._send(401, {"error": "bad token"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 25_000_000:
            return self._send(413, {"error": "too large"})
        body = self.rfile.read(n)
        try:
            if self.path == "/letter":
                return self._send(200, {"items": read_letter(body)})
            if self.path == "/format":
                return self._send(200, format_recipe(json.loads(body)))
            if self.path == "/classify":
                return self._send(200, classify(json.loads(body)))
            if self.path == "/plan":
                return self._send(200, plan(json.loads(body)))
            if self.path == "/recipes":
                req = json.loads(body)
                return self._send(200, {"recipes": recipes(req["items"], int(req.get("count", 4)), req.get("notes", ""), req.get("request", ""), req.get("tastes"))})
        except HelperError as exc:
            return self._send(502, {"error": str(exc)})
        except (ValueError, KeyError, TypeError) as exc:
            return self._send(400, {"error": f"bad request: {exc}"})
        self._send(404, {"error": "not found"})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8200)
    ap.add_argument("--token-file", default=os.path.expanduser("~/.csa-helper/token"))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    with open(args.token_file) as f:
        Handler.token = f.read().strip()
    if len(Handler.token) < 20:
        raise SystemExit("token file must hold a long random token")
    log.info("claude binary: %s", CLAUDE)
    ThreadingHTTPServer(("0.0.0.0", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
