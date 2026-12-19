"""Private Broadsheet editions at /b/: upload with the token, read as the reader only."""

import pytest

from tests.integration.conftest import make_client

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _configured(monkeypatch):
    monkeypatch.setattr("app.broadsheet.settings.broadsheet_upload_token", TOKEN)
    monkeypatch.setattr("app.broadsheet.settings.broadsheet_reader_email", "User@Test.com")
    monkeypatch.setattr("app.main.settings.broadsheet_reader_email", "User@Test.com")


@pytest.fixture
async def reader(engine, test_user):  # test_user's email is user@test.com
    async with make_client(engine, test_user) as c:
        yield c
    from app.main import app

    app.dependency_overrides.clear()


@pytest.fixture
async def other(engine, test_admin):
    async with make_client(engine, test_admin) as c:
        yield c
    from app.main import app

    app.dependency_overrides.clear()


@pytest.fixture
async def anon(engine):
    async with make_client(engine, None) as c:
        yield c
    from app.main import app

    app.dependency_overrides.clear()


async def test_upload_then_read_as_reader(reader):
    r = await reader.put("/b/upload/2026-12-18.html", content=b"<p>news</p>", headers=AUTH)
    assert r.status_code == 204
    r = await reader.put("/b/upload/2026-12-18-map.jpg", content=b"\xff\xd8jpg", headers=AUTH)
    assert r.status_code == 204

    r = await reader.get("/b/2026-12-18.html")
    assert r.status_code == 200
    assert r.text == "<p>news</p>"
    assert r.headers["content-type"].startswith("text/html")
    assert "noindex" in r.headers["x-robots-tag"]

    r = await reader.get("/b/2026-12-18-map.jpg")
    assert r.headers["content-type"] == "image/jpeg"

    r = await reader.get("/b/")
    assert '<a href="2026-12-18.html">2026-12-18</a>' in r.text
    assert "noindex" in r.headers["x-robots-tag"]


async def test_reupload_replaces(reader):
    await reader.put("/b/upload/2026-12-18.html", content=b"old", headers=AUTH)
    await reader.put("/b/upload/2026-12-18.html", content=b"new", headers=AUTH)
    assert (await reader.get("/b/2026-12-18.html")).text == "new"


async def test_index_newest_first(reader):
    for d in ["2026-12-14", "2026-12-22", "2026-12-18"]:
        await reader.put(f"/b/upload/{d}.html", content=b"x", headers=AUTH)
    text = (await reader.get("/b/")).text
    assert text.index("2026-12-22") < text.index("2026-12-18") < text.index("2026-12-14")


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN}]
)
async def test_upload_needs_the_token(anon, headers):
    r = await anon.put("/b/upload/2026-12-18.html", content=b"x", headers=headers)
    assert r.status_code == 404


@pytest.mark.parametrize(
    "name", ["../etc.html", "2026-12-18.exe", "notes.html", "2026-12-18-map.gif"]
)
async def test_upload_rejects_odd_names(anon, name):
    r = await anon.put(f"/b/upload/{name}", content=b"x", headers=AUTH)
    assert r.status_code in (400, 404, 405)  # 405: "../" is normalized away to a read-only path


async def test_upload_size_cap(anon):
    r = await anon.put(
        "/b/upload/2026-12-18.html", content=b"x" * (5 * 1024 * 1024 + 1), headers=AUTH
    )
    assert r.status_code == 413


async def test_other_member_gets_404(other):
    await other.put("/b/upload/2026-12-18.html", content=b"x", headers=AUTH)
    assert (await other.get("/b/")).status_code == 404
    assert (await other.get("/b/2026-12-18.html")).status_code == 404


async def test_signed_out_goes_to_login(anon):
    r = await anon.get("/b/2026-12-18.html")
    assert r.status_code == 302 and r.headers["location"] == "/auth/login"


async def test_off_when_unconfigured(reader, monkeypatch):
    monkeypatch.setattr("app.broadsheet.settings.broadsheet_upload_token", "")
    monkeypatch.setattr("app.broadsheet.settings.broadsheet_reader_email", "")
    monkeypatch.setattr("app.main.settings.broadsheet_reader_email", "")
    assert (
        await reader.put("/b/upload/2026-12-18.html", content=b"x", headers=AUTH)
    ).status_code == 404
    assert (await reader.get("/b/")).status_code == 404


async def test_missing_edition_404(reader):
    assert (await reader.get("/b/2030-01-01.html")).status_code == 404
