"""Tests for the Reddit client (Google search box limited to reddit.com)."""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx

from monster_search.clients import reddit
from monster_search.clients.reddit import RedditBudgetSpent, RedditClient
from monster_search.config import Config
from monster_search.models import SearchResult

TOKEN_URL = "https://cse.google.com/cse/cse.js"
SEARCH_URL = "https://cse.google.com/cse/element/v1"


def _token_js(token: str = "tok123") -> str:
    opts = {"cse_token": token, "cselibVersion": "lib9", "exp": ["csqr", "cc"]}
    return f"(function(opts_){{/* loader */}})({json.dumps(opts)});"


def _jsonp(results: list[dict] | None = None, error: dict | None = None) -> str:
    body: dict = {"cursor": {"currentPageIndex": 0}}
    if results is not None:
        body["results"] = results
    if error is not None:
        body["error"] = error
    return f"/*O_o*/\n_({json.dumps(body)});"


RESULTS = [
    {
        "unescapedUrl": "https://www.reddit.com/r/selfhosted/",
        "titleNoFormatting": "r/selfhosted - Reddit",
        "contentNoFormatting": "r/selfhosted: A place to share...",
    },
    {
        "unescapedUrl": "https://www.reddit.com/r/selfhosted/comments/abc123/best_search_aggregators/",
        "titleNoFormatting": "Best search aggregators in 2026 : r/selfhosted - Reddit",
        "contentNoFormatting": "5 hours ago ... I've been looking for a good search tool",
    },
    {
        "unescapedUrl": "https://www.reddit.com/r/selfhosted/comments/abc123/best_search_aggregators/?rdt=1",
        "titleNoFormatting": "Best search aggregators in 2026 : r/selfhosted - Reddit",
        "contentNoFormatting": "duplicate of the post above",
    },
    {
        "unescapedUrl": "https://old.reddit.com/r/docker/comments/def456/searxng_vs_alternatives/",
        "titleNoFormatting": "SearXNG vs alternatives - Reddit",
        "contentNoFormatting": "Nov 28, 2026 ... Skip to main content SearXNG or Whoogle?",
    },
]


@pytest.fixture
def config(monkeypatch) -> Config:
    monkeypatch.setenv("MONSTER_REDDIT_CSE_IDS", "box1,box2")
    monkeypatch.setenv("MONSTER_SOCKS_PROXIES", "socks5://10.0.0.2:1085")
    return Config()


def test_not_configured_says_which_setting_is_missing():
    with pytest.raises(RuntimeError, match="MONSTER_REDDIT_CSE_IDS"):
        RedditClient(Config()).search("anything")


@respx.mock
def test_never_searches_from_the_machines_own_address(monkeypatch):
    monkeypatch.setenv("MONSTER_REDDIT_CSE_IDS", "box1")
    token = respx.get(TOKEN_URL)

    with pytest.raises(RuntimeError, match="MONSTER_SOCKS_PROXIES"):
        RedditClient(Config()).search("x")
    assert token.call_count == 0
    assert not reddit.STATE_PATH.exists()


@respx.mock
def test_search_keeps_posts_only_and_cleans_them(config):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text=_token_js()))
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=_jsonp(RESULTS)))

    results = RedditClient(config).search("search aggregators", max_results=10)

    assert [type(r) for r in results] == [SearchResult, SearchResult]
    first, second = results
    assert first.title == "Best search aggregators in 2026 [r/selfhosted]"
    assert first.url == "https://reddit.com/r/selfhosted/comments/abc123/best_search_aggregators/"
    assert first.snippet == "I've been looking for a good search tool"
    assert first.source == "reddit"
    expected_day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 5 * 3600))
    assert first.published == expected_day
    assert second.title == "SearXNG vs alternatives [r/docker]"
    assert second.url.startswith("https://reddit.com/r/docker/comments/def456/")
    assert second.published == "2026-11-28"
    assert second.snippet == "SearXNG or Whoogle?"


@respx.mock
def test_search_sends_token_query_and_date_window(config):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text=_token_js("abc")))
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=_jsonp([])))

    RedditClient(config).search("python asyncio", days=2)

    params = route.calls[0].request.url.params
    assert params["cx"] == "box1"
    assert params["q"] == "python asyncio"
    assert params["cse_tok"] == "abc"
    assert params["exp"] == "csqr,cc"
    assert params["sort"].startswith("date:r:")


@respx.mock
def test_google_refusal_moves_to_the_next_box(config):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text=_token_js()))
    route = respx.get(SEARCH_URL).mock(side_effect=[
        httpx.Response(200, text=_jsonp(error={"code": 429, "message": "slow down"})),
        httpx.Response(200, text=_jsonp(RESULTS)),
    ])

    results = RedditClient(config).search("x")

    assert len(results) == 2
    assert [c.request.url.params["cx"] for c in route.calls] == ["box1", "box2"]


@respx.mock
def test_a_deleted_box_is_skipped(config):
    respx.get(TOKEN_URL, params={"cx": "box1"}).mock(
        return_value=httpx.Response(200, text="(function(opts_){})({});")
    )
    respx.get(TOKEN_URL, params={"cx": "box2"}).mock(
        return_value=httpx.Response(200, text=_token_js())
    )
    route = respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=_jsonp(RESULTS)))

    assert len(RedditClient(config).search("x")) == 2
    assert [c.request.url.params["cx"] for c in route.calls] == ["box2"]


@respx.mock
def test_every_failure_is_reported_when_nothing_works(config):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text=_token_js()))
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text="<html>captcha</html>"))

    with pytest.raises(RuntimeError, match="every search box and exit failed") as err:
        RedditClient(config).search("x")
    assert str(err.value).count("unreadable answer") == 2


@respx.mock
def test_timeout_is_a_failure_not_a_crash(config):
    respx.get(TOKEN_URL).mock(side_effect=httpx.ReadTimeout("timed out"))

    with pytest.raises(RuntimeError, match="ReadTimeout"):
        RedditClient(config).search("x")


@respx.mock
def test_each_search_spends_one_slot_of_the_hourly_budget(config):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text=_token_js()))
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=_jsonp([])))

    RedditClient(config).search("a")
    RedditClient(config).search("b")

    state = json.loads(reddit.STATE_PATH.read_text(encoding="utf-8"))
    assert len(state["calls"]) == 2


def test_spent_budget_refuses_without_calling_google(config):
    now = time.time()
    reddit.STATE_PATH.write_text(
        json.dumps({"calls": [now - 10] * reddit.HOURLY_CAP}), encoding="utf-8"
    )
    with pytest.raises(RedditBudgetSpent, match="hourly budget"):
        RedditClient(config).search("x")


def test_slots_older_than_an_hour_are_released(config):
    reddit.STATE_PATH.write_text(
        json.dumps({"calls": [time.time() - 3700] * reddit.HOURLY_CAP}), encoding="utf-8"
    )
    reddit._take_slot()
    state = json.loads(reddit.STATE_PATH.read_text(encoding="utf-8"))
    assert len(state["calls"]) == 1


def test_probe_result_is_reused_only_while_fresh():
    reddit.save_probe(True, "", now=1000.0)
    assert reddit.last_probe(3600, now=1000.0 + 3599) == (True, "")
    assert reddit.last_probe(3600, now=1000.0 + 3601) is None


@respx.mock
@pytest.mark.asyncio
async def test_async_search(config):
    respx.get(TOKEN_URL).mock(return_value=httpx.Response(200, text=_token_js()))
    respx.get(SEARCH_URL).mock(return_value=httpx.Response(200, text=_jsonp(RESULTS)))

    results = await RedditClient(config).asearch("x", max_results=1)

    assert len(results) == 1
    assert results[0].source == "reddit"
