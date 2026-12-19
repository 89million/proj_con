"""Tests for the forgiving OpenLibrary cover lookup. No network: httpx is faked."""

from unittest.mock import patch

import httpx

import app.main as main

COVER = "https://covers.openlibrary.org/b/id/{}-L.jpg"
# tests/conftest.py swaps fetch_cover_url for a stub in every test; keep the
# real one, captured at import time, and fake only its network calls.
REAL_FETCH_COVER_URL = main.fetch_cover_url
POLICEMAN = [{"cover_i": 296165, "author_name": ["Flann O'Brien"]}]


class FakeClient:
    """Stands in for httpx.AsyncClient. `answer(params)` returns the docs for a
    search; every call's params are recorded in `calls`."""

    def __init__(self, answer, fail=False):
        self.answer = answer
        self.fail = fail
        self.calls = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None):
        self.calls.append(dict(params))
        if self.fail:
            raise httpx.ConnectTimeout("slow")
        request = httpx.Request("GET", url)
        return httpx.Response(200, json={"docs": self.answer(params)}, request=request)


def strict_openlibrary(params):
    """Mimics OpenLibrary's literal matching for one book."""
    title_ok = params["title"].lower() == "the third policeman"
    author_ok = params.get("author", "Flann O'Brien") in ("Flann O'Brien", "Flann")
    return POLICEMAN if title_ok and author_ok else []


async def lookup(title, author, answer=strict_openlibrary, fail=False):
    fake = FakeClient(answer, fail=fail)
    with patch.object(main.httpx, "AsyncClient", fake):
        url = await REAL_FETCH_COVER_URL(title, author)
    return url, fake.calls


async def test_exact_match_uses_one_search():
    url, calls = await lookup("The Third Policeman", "Flann O'Brien")
    assert url == COVER.format(296165)
    assert len(calls) == 1


async def test_misspelled_author_falls_back_to_title_alone():
    for typed in ("Flann OBrien", "Flann O'Brian", "Flan O'Brien"):
        url, calls = await lookup("The Third Policeman", typed)
        assert url == COVER.format(296165), typed
        assert "author" not in calls[-1]


async def test_subtitle_is_dropped_before_giving_up():
    url, calls = await lookup("The Third Policeman: A Novel", "Flann O'Brien")
    assert url == COVER.format(296165)
    assert calls[1]["title"] == "The Third Policeman"


async def test_title_only_fallback_rejects_a_different_author():
    def same_title_other_book(params):
        if "author" in params:
            return []
        return [{"cover_i": 999, "author_name": ["Somebody Else"]}]

    url, _ = await lookup("The Third Policeman", "Flann O'Brien", answer=same_title_other_book)
    assert url is None


async def test_skips_results_without_a_cover():
    def first_has_no_cover(params):
        return [{"author_name": ["Flann O'Brien"]}, {"cover_i": 8748, "author_name": ["F O'Brien"]}]

    url, _ = await lookup("The Third Policeman", "Flann O'Brien", answer=first_has_no_cover)
    assert url == COVER.format(8748)


async def test_network_failure_returns_none():
    url, calls = await lookup("The Third Policeman", "Flann O'Brien", fail=True)
    assert url is None
    assert len(calls) == 1  # no retries piled onto a slow OpenLibrary


async def test_blank_title_makes_no_request():
    url, calls = await lookup("   ", "Flann O'Brien")
    assert url is None
    assert calls == []


def test_trusted_cover_url_accepts_only_openlibrary_covers():
    good = COVER.format(296165)
    assert main.trusted_cover_url(good) == good
    for bad in (
        None,
        "",
        "https://evil.example/x.jpg",
        "javascript:alert(1)",
        "https://covers.openlibrary.org/b/id/1-L.jpg?x=1",
        "http://covers.openlibrary.org/b/id/1-L.jpg",
    ):
        assert main.trusted_cover_url(bad) is None
