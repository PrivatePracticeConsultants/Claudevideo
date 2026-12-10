"""Pre-load the dashboard's slow screens at launch (0.8.8).

Every whole-store summary (Market overview, the Explorer's strip, Rate
changes, a code's trend …) is cached in memory per data generation, so after
each start the first visit to each recomputed it from the whole store — up
to a minute or more on a 1.5-billion-rate store, while the user waited.

`serve` now asks those questions itself, as soon as it is up and again after
every analytics update, through the app's own routes (so the answer lands in
exactly the cache the screen reads). Which questions:

  * the screens a fresh dashboard opens (DEFAULT_URLS), and
  * every GET the user waited on for more than LEARN_MIN_S seconds, with its
    exact filters ("Tennessee", "PT", a code) — remembered in
    store/warm_urls.json, newest first, at most MAX_LEARNED.

Downloads (CSV / ZIP / PDF / HTML reports) are never replayed: they are not
cached, so replaying one would only spend the time again. Every failure here
is logged and skipped — pre-loading never stands in the way of the app.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

WARM_HEADER = "x-mrfx-warm"
LEARN_MIN_S = 3.0
MAX_LEARNED = 30
REQUEST_TIMEOUT_S = 1800.0
FILE_NAME = "warm_urls.json"

# what the dashboard requests when it opens (captured from a real browser
# session: the Explorer is the landing screen; Overview is one click away)
DEFAULT_URLS = (
    "/api/stats",
    "/api/overview",
    "/api/summary?grain=tin&latest=1&dollar_only=1",
    "/api/rates?grain=tin&latest=1&dollar_only=1&sort=negotiated_rate&dir=desc&page=1&page_size=100",
    "/api/payers",
    "/api/months",
    "/api/states",
    "/api/benchmark/subjects",
)

# never learned / replayed: downloads and reports (uncached), live polls,
# anything that changes or streams state
_SKIP_SUFFIXES = (".csv", ".zip", ".pdf", ".html", ".xlsx", ".json.zip")
_SKIP_PARTS = ("/download", "/export", "/report", "/progress", "/jobs", "/packets",
               "/files", "/urls", "/analytics", "/boot", "/stop", "/events")

# POST analyses that only READ and keep their answer (Store.cached): Growth
# (payer trajectory), Rate changes, Leaderboard, Leads. They were never
# learned (only GETs were) — on a very large store the national Growth
# screen took minutes the first time after every data update, with the user
# waiting (0.9.3: 21.8 s on a 28.5 M-row spine, growing with it). Learned
# with their exact JSON body and replayed like the GETs.
POST_LEARNABLE = ("/api/trajectory", "/api/changes", "/api/leaderboard", "/api/leads")

_lock = threading.Lock()


def learnable(path: str) -> bool:
    if not path.startswith("/api/"):
        return False
    low = path.lower()
    return not (low.endswith(_SKIP_SUFFIXES) or any(p in low for p in _SKIP_PARTS))


def _file(store_dir) -> Path:
    return Path(store_dir) / FILE_NAME


def _key(url: str, body) -> str:
    """What makes two remembered requests the same question."""
    return url if body is None else url + " " + json.dumps(body, sort_keys=True)


def learned(store_dir) -> list:
    """Remembered requests, newest first: a URL (a GET) or
    {"url", "body"} (a POST in POST_LEARNABLE)."""
    try:
        got = json.loads(_file(store_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    out = []
    for e in got if isinstance(got, list) else []:
        if not isinstance(e, dict) or not e.get("url"):
            continue
        if e.get("method") == "POST":
            if urlsplit(str(e["url"])).path in POST_LEARNABLE and isinstance(e.get("body"), dict):
                out.append({"url": str(e["url"]), "body": e["body"]})
        else:
            out.append(str(e["url"]))
    return out


def remember(store_dir, url: str, seconds: float, body: dict | None = None) -> None:
    """Note a slow dashboard request (newest first, de-duplicated): a GET, or
    with `body` a POST analysis in POST_LEARNABLE. Never raises."""
    try:
        path = urlsplit(url).path
        if seconds < LEARN_MIN_S:
            return
        if body is None and not learnable(path):
            return
        if body is not None and (path not in POST_LEARNABLE or not isinstance(body, dict)):
            return
        key = _key(url, body)
        with _lock:
            f = _file(store_dir)
            try:
                rows = json.loads(f.read_text(encoding="utf-8"))
                rows = [r for r in rows if isinstance(r, dict)
                        and _key(r.get("url"), r.get("body") if r.get("method") == "POST"
                                 else None) != key]
            except (OSError, ValueError, TypeError):
                rows = []
            row = {"url": url, "seconds": round(seconds, 1),
                   "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            if body is not None:
                row.update(method="POST", body=body)
            rows.insert(0, row)
            tmp = f.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(rows[:MAX_LEARNED], indent=1), encoding="utf-8")
            tmp.replace(f)
    except Exception:  # noqa: BLE001 — remembering is a convenience
        log.debug("could not remember a slow request", exc_info=True)


def plan(store_dir) -> list:
    """The defaults, then what the user waited on (newest first), once each:
    URLs (GET) and {"url", "body"} (POST)."""
    out, seen = [], set()
    for u in (*DEFAULT_URLS, *learned(store_dir)):
        if isinstance(u, dict):
            k = _key(u["url"], u["body"])
            ok = urlsplit(u["url"]).path in POST_LEARNABLE
        else:
            k, ok = u, learnable(urlsplit(u).path)
        if ok and k not in seen:
            seen.add(k)
            out.append(u)
    return out


def warm(base_url: str, urls: list, stop: threading.Event | None = None,
         client=None) -> dict:
    """Ask each in turn (one at a time — a pre-load must not crowd out the
    user): a URL is a GET, {"url", "body"} a POST. Returns {key: seconds |
    "error …"}."""
    import httpx
    own = client is None
    client = client or httpx.Client(base_url=base_url, timeout=REQUEST_TIMEOUT_S,
                                    trust_env=False, headers={WARM_HEADER: "1"})
    out: dict[str, float | str] = {}
    try:
        for u in urls:
            if stop is not None and stop.is_set():
                break
            t0 = time.monotonic()
            key = _key(u["url"], u["body"]) if isinstance(u, dict) else u
            try:
                if isinstance(u, dict):
                    r = client.post(u["url"], json=u["body"], headers={WARM_HEADER: "1"})
                else:
                    r = client.get(u, headers={WARM_HEADER: "1"})
                out[key] = (round(time.monotonic() - t0, 2) if r.status_code < 400
                            else f"error {r.status_code}")
            except Exception as e:  # noqa: BLE001 — skip it, try the next
                out[key] = f"error {type(e).__name__}"
    finally:
        if own:
            client.close()
    return out


class SlowRequestMiddleware:
    """Remember every dashboard GET — and every POST analysis in
    POST_LEARNABLE, with its body — that took LEARN_MIN_S or longer, so the
    next launch (and every analytics update) pre-loads it. Pre-load requests
    themselves are not counted."""

    def __init__(self, app, store_dir=None):
        self.app = app
        self.store_dir = store_dir

    async def __call__(self, scope, receive, send):
        method, path = scope.get("method"), scope.get("path", "")
        is_post = method == "POST" and path in POST_LEARNABLE
        if (scope["type"] != "http" or self.store_dir is None
                or not (is_post or (method == "GET" and learnable(path)))):
            return await self.app(scope, receive, send)
        if any(k.lower() == WARM_HEADER.encode() for k, _v in scope.get("headers") or []):
            return await self.app(scope, receive, send)
        t0 = time.monotonic()
        status = {"code": 0}
        body = bytearray()

        async def reading():
            message = await receive()
            if is_post and message.get("type") == "http.request" and len(body) < 1 << 16:
                body.extend(message.get("body", b""))
            return message

        async def tracked(message):
            if message["type"] == "http.response.start":
                status["code"] = message.get("status", 0)
            await send(message)
        await self.app(scope, reading if is_post else receive, tracked)
        took = time.monotonic() - t0
        if is_post:
            if status["code"] == 200 and took >= LEARN_MIN_S:
                try:
                    parsed = json.loads(bytes(body) or b"null")
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    import asyncio
                    await asyncio.to_thread(remember, self.store_dir, path, took, parsed)
            return
        if status["code"] == 200 and took >= LEARN_MIN_S:
            from urllib.parse import parse_qsl, urlencode
            # per-request tokens (a progress bar id, a cache-buster) would
            # make the replayed question a different one
            qs = urlencode([(k, v) for k, v in parse_qsl(scope.get("query_string", b"").decode("latin-1"),
                                                        keep_blank_values=True)
                            if k not in ("progress", "_", "t", "ts")])
            url = scope["path"] + (f"?{qs}" if qs else "")
            import asyncio
            await asyncio.to_thread(remember, self.store_dir, url, took)
