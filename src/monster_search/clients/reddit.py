"""Reddit search client, through a Google search box limited to reddit.com.

Reddit closed every unauthenticated door in 2026: ``/search.rss`` answers 404
since 2026-11-13, the JSON API answers 403, and new Data API apps wait on manual
approval. Google still runs free "Programmable Search" boxes limited to chosen
sites, and the script any website embeds to show one answers with JSON. A box
limited to reddit.com is therefore a working Reddit search.

Each box has a public ID. Put one or more in ``MONSTER_REDDIT_CSE_IDS``
(comma-separated). They are tried in order, so a box its owner deletes costs one
failed attempt, not the engine. With none set the engine reports itself as not
configured.

Requests leave only through ``MONSTER_SOCKS_PROXIES``, never this machine's own
address: Google's terms forbid automated queries, so a block would land on that
address. Every caller on the machine shares one hourly budget (``HOURLY_CAP``)
kept in ``~/.cache/monster-search/reddit-budget.json``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from monster_search.config import Config
from monster_search.models import SearchResult

logger = logging.getLogger(__name__)

_TOKEN_URL = "https://cse.google.com/cse/cse.js"
_SEARCH_URL = "https://cse.google.com/cse/element/v1"
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# Google answers at most 20 results per request.
_PAGE_SIZE = 20

HOURLY_CAP = 60
STATE_PATH = Path.home() / ".cache" / "monster-search" / "reddit-budget.json"
_state_lock = threading.Lock()

_POST_URL = re.compile(
    r"^https?://(?:www\.|old\.|np\.)?reddit\.com(/r/([A-Za-z0-9_]+)/comments/[a-z0-9]+[^?#]*)",
    re.I,
)
_AGE_PREFIX = re.compile(
    r"^(\d+)\s+(minute|hour|day|week)s?\s+ago\b[\s.·]*", re.I
)
_DATE_PREFIX = re.compile(r"^([A-Z][a-z]{2} \d{1,2}, \d{4})\b[\s.·]*")
_TITLE_TAIL = re.compile(r"(?:\s*:\s*r/\w+)?(?:\s*-\s*Reddit)?\s*$", re.I)
_AGE_UNITS = {"minute": 60, "hour": 3600, "day": 86400, "week": 604800}


class RedditBudgetSpent(RuntimeError):
    """The shared hourly budget is used up; waiting is the fix."""


class _BoxGone(Exception):
    """This search box ID no longer answers; move to the next ID."""


class _Refused(Exception):
    """Google refused this address or answered nonsense; move to the next exit."""


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    try:
        tmp.replace(STATE_PATH)
    except OSError as exc:
        # Another process holding the file open on Windows. Bookkeeping must not
        # fail a search, but losing a write undercounts the budget, so say so.
        logger.warning("reddit budget not saved (%s); the hourly count may run low", exc)
        tmp.unlink(missing_ok=True)


def _take_slot(now: float | None = None) -> None:
    now = time.time() if now is None else now
    with _state_lock:
        state = _load_state()
        calls = [t for t in state.get("calls", []) if now - t < 3600]
        if len(calls) >= HOURLY_CAP:
            wait_min = int((3600 - (now - min(calls))) // 60) + 1
            raise RedditBudgetSpent(
                f"reddit: the hourly budget of {HOURLY_CAP} searches is spent; "
                f"the next one frees in about {wait_min} min"
            )
        calls.append(now)
        state["calls"] = calls
        _save_state(state)


def last_probe(max_age: float, now: float | None = None) -> tuple[bool, str] | None:
    """The health probe's stored result if it is younger than ``max_age`` seconds."""
    now = time.time() if now is None else now
    probe = _load_state().get("probe") or {}
    if probe and now - probe.get("at", 0) < max_age:
        return bool(probe.get("ok")), str(probe.get("detail", ""))
    return None


def save_probe(ok: bool, detail: str, now: float | None = None) -> None:
    now = time.time() if now is None else now
    with _state_lock:
        state = _load_state()
        state["probe"] = {"at": now, "ok": ok, "detail": detail}
        _save_state(state)


def _token(client: httpx.Client, cx: str) -> dict[str, str]:
    resp = client.get(_TOKEN_URL, params={"cx": cx})
    if resp.status_code == 429:
        raise _Refused("HTTP 429 on the token request")
    text = resp.text
    try:
        opts = json.loads(text[text.rfind("({") + 1 : text.rfind("});") + 1])
    except ValueError:
        opts = {}
    if resp.status_code != 200 or not opts.get("cse_token"):
        raise _BoxGone(f"search box {cx} gave no token (HTTP {resp.status_code})")
    exp = opts.get("exp")
    return {
        "cse_tok": opts["cse_token"],
        "cselibv": opts.get("cselibVersion", ""),
        "exp": ",".join(exp) if exp else "",
    }


def _query(
    client: httpx.Client, cx: str, tok: dict[str, str], query: str, days: int | None
) -> list[dict]:
    args = {
        "rsz": "filtered_cse",
        "num": str(_PAGE_SIZE),
        "hl": "en",
        "cselibv": tok["cselibv"],
        "cx": cx,
        "q": query,
        "safe": "off",
        "cse_tok": tok["cse_tok"],
        "callback": "_",
        "rurl": "",
        "searchtype": "",
    }
    if tok["exp"]:
        args["exp"] = tok["exp"]
    if days:
        end = datetime.now(timezone.utc)
        start = end - timedelta(days=days)
        args["sort"] = f"date:r:{start:%Y%m%d}:{end:%Y%m%d}"
    resp = client.get(_SEARCH_URL, params=args, headers={"Referer": "https://cse.google.com/"})
    if resp.status_code == 429:
        raise _Refused("HTTP 429")
    body = resp.text
    try:
        data = json.loads(body[body.find("{") : body.rfind("}") + 1])
    except ValueError:
        raise _Refused(f"HTTP {resp.status_code} with an unreadable answer") from None
    if err := data.get("error"):
        raise _Refused(f"Google error {err.get('code')}: {str(err.get('message'))[:120]}")
    return data.get("results") or []


def _published(match: re.Match[str] | None, absolute: re.Match[str] | None) -> str | None:
    if match:
        seconds = int(match.group(1)) * _AGE_UNITS[match.group(2).lower()]
        return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime("%Y-%m-%d")
    if absolute:
        try:
            return datetime.strptime(absolute.group(1), "%b %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            return None
    return None


def parse_results(items: list[dict], max_results: int) -> list[SearchResult]:
    """Keep post links only, one result per post, with Google's title noise removed."""
    results: list[SearchResult] = []
    seen: set[str] = set()
    for item in items:
        m = _POST_URL.match(item.get("unescapedUrl") or "")
        if not m:
            continue
        path, sub = m.group(1), m.group(2)
        if path in seen:
            continue
        seen.add(path)
        title = _TITLE_TAIL.sub("", item.get("titleNoFormatting") or "").strip()
        content = (item.get("contentNoFormatting") or "").replace("\n", " ").strip()
        age = _AGE_PREFIX.match(content)
        absolute = None if age else _DATE_PREFIX.match(content)
        published = _published(age, absolute)
        prefix = age or absolute
        if prefix:
            content = content[prefix.end():]
        content = content.removeprefix("Skip to main content").strip(" .")
        results.append(
            SearchResult(
                title=f"{title} [r/{sub}]",
                url=f"https://reddit.com{path}",
                snippet=content[:500],
                source="reddit",
                published=published,
            )
        )
        if len(results) >= max_results:
            break
    return results


class RedditClient:
    """Search Reddit posts through a Google search box limited to reddit.com."""

    def __init__(self, config: Config | None = None) -> None:
        self._config = config or Config()

    def search(
        self, query: str, *, max_results: int | None = None, days: int | None = None
    ) -> list[SearchResult]:
        """Up to 20 Reddit posts for ``query``; ``days`` keeps only recent ones."""
        ids = self._config.reddit_cse_ids
        if not ids:
            raise RuntimeError(
                "reddit is not configured: set MONSTER_REDDIT_CSE_IDS to one or more "
                "Google search box IDs limited to reddit.com"
            )
        exits = self._config.socks_proxies
        if not exits:
            raise RuntimeError(
                "reddit needs MONSTER_SOCKS_PROXIES: it never searches from this "
                "machine's own address"
            )
        max_results = min(max_results or self._config.max_results, _PAGE_SIZE)
        _take_slot()
        failures: list[str] = []
        dead_exits: set[str] = set()
        for cx in ids:
            for proxy in exits:
                if proxy in dead_exits:
                    continue
                try:
                    with httpx.Client(
                        proxy=proxy,
                        timeout=self._config.reddit_timeout,
                        headers={"User-Agent": _USER_AGENT},
                        follow_redirects=True,
                    ) as client:
                        items = _query(client, cx, _token(client, cx), query, days)
                except _BoxGone as exc:
                    # A block page on one exit looks the same as a deleted box,
                    # so the other exits still get their turn.
                    failures.append(f"{proxy}: {exc}")
                    continue
                except _Refused as exc:
                    failures.append(f"{proxy}: {exc}")
                    continue
                except (httpx.ConnectError, httpx.ProxyError) as exc:
                    dead_exits.add(proxy)
                    failures.append(f"{proxy}: {type(exc).__name__}")
                    continue
                except httpx.HTTPError as exc:
                    failures.append(f"{proxy}: {type(exc).__name__}")
                    continue
                return parse_results(items, max_results)
        raise RuntimeError("reddit: every search box and exit failed: " + "; ".join(failures))

    async def asearch(
        self, query: str, *, max_results: int | None = None, days: int | None = None
    ) -> list[SearchResult]:
        """Async form of :meth:`search`."""
        return await asyncio.to_thread(self.search, query, max_results=max_results, days=days)
