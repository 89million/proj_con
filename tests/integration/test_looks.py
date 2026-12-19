"""Integration tests for the admin-only make-over look switcher."""

from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import create_session_token
from app.database import get_db
from app.looks import LOOK_COOKIE, LOOKS, resolve
from app.main import app, get_user_or_none, require_admin, require_user

from .conftest import make_client

SWITCHER = 'action="/admin/look"'
STYLESHEET = "/static/looks.css"


def make_cookie_client(engine):
    """Client that overrides only the DB, so real cookie-based auth runs."""
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_db():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    for dep in (get_user_or_none, require_user, require_admin):
        app.dependency_overrides.pop(dep, None)

    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_resolve_known_and_unknown_values():
    assert resolve("late-dark") == LOOKS["late-dark"]
    assert resolve("late-dark").family == "late"
    assert resolve("late-dark").shade == "dark"
    for value in (None, "", "classic", "nope", "LATE"):
        assert resolve(value) is None


def test_every_look_has_fonts_and_a_known_shade():
    from app.looks import FONT_URLS

    for look in LOOKS.values():
        assert look.family in FONT_URLS
        assert look.shade in ("light", "dark")


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


async def test_admin_sets_look_cookie_and_returns_to_page(engine, test_admin):
    async with make_client(engine, test_admin) as client:
        resp = await client.post("/admin/look", data={"look": "twoink", "return_to": "/history"})
    assert resp.status_code == 302
    assert resp.headers["location"] == "/history"
    assert f"{LOOK_COOKIE}=twoink" in resp.headers.get("set-cookie", "")


async def test_admin_can_pick_classic(engine, test_admin):
    async with make_client(engine, test_admin) as client:
        resp = await client.post("/admin/look", data={"look": "classic", "return_to": "/"})
    assert resp.status_code == 302
    assert f"{LOOK_COOKIE}=classic" in resp.headers.get("set-cookie", "")


async def test_empty_or_unknown_value_clears_cookie(engine, test_admin):
    """Clearing the cookie puts the admin back on the site default."""
    for value in ("", "bogus"):
        async with make_client(engine, test_admin) as client:
            client.cookies.set(LOOK_COOKIE, "late")
            resp = await client.post("/admin/look", data={"look": value, "return_to": "/"})
        set_cookie = resp.headers.get("set-cookie", "")
        assert resp.status_code == 302
        assert LOOK_COOKIE in set_cookie
        assert f"{LOOK_COOKIE}=late" not in set_cookie  # deletion, not re-set
        assert "bogus" not in set_cookie
        assert "max-age=0" in set_cookie.lower()


async def test_look_rejects_external_return_to(engine, test_admin):
    for bad in ("https://evil.example/", "//evil.example/x"):
        async with make_client(engine, test_admin) as client:
            resp = await client.post("/admin/look", data={"look": "late", "return_to": bad})
        assert resp.status_code == 302
        assert resp.headers["location"] == "/"


async def test_non_admin_cannot_set_a_look(engine, test_user):
    """Real auth: a member gets a 403 and never receives the cookie."""
    async with make_cookie_client(engine) as client:
        client.cookies.set("session", create_session_token(test_user.id))
        resp = await client.post("/admin/look", data={"look": "late", "return_to": "/"})
    app.dependency_overrides.clear()
    assert resp.status_code == 403
    assert LOOK_COOKIE not in resp.headers.get("set-cookie", "")


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


DEFAULT_MARKUP = 'data-look="late" data-shade="dark"'


def test_default_is_late_edition_ink():
    from app import looks

    assert looks.default_look() == LOOKS["late-dark"]
    assert looks.look_for(False, None) == LOOKS["late-dark"]
    assert looks.look_for(False, "classic") == LOOKS["late-dark"]  # members can't opt out
    assert looks.look_for(False, "twoink") == LOOKS["late-dark"]
    assert looks.look_for(True, None) == LOOKS["late-dark"]
    assert looks.look_for(True, "bogus") == LOOKS["late-dark"]
    assert looks.look_for(True, "twoink") == LOOKS["twoink"]
    assert looks.look_for(True, "classic") is None


async def test_signed_out_pages_get_the_default(engine):
    async with make_cookie_client(engine) as client:
        resp = await client.get("/how-it-works")
    app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert DEFAULT_MARKUP in resp.text
    assert SWITCHER not in resp.text


async def test_member_gets_default_and_no_switcher(engine, test_user):
    async with make_client(engine, test_user) as client:
        resp = await client.get("/settings")
    assert resp.status_code == 200
    assert DEFAULT_MARKUP in resp.text
    assert STYLESHEET in resp.text
    assert SWITCHER not in resp.text


async def test_member_cookie_is_ignored(engine, test_user):
    """Real auth: a look cookie on a member's browser changes nothing."""
    for value in ("classic", "twoink"):
        async with make_cookie_client(engine) as client:
            client.cookies.set("session", create_session_token(test_user.id))
            client.cookies.set(LOOK_COOKIE, value)
            resp = await client.get("/settings")
        app.dependency_overrides.clear()
        assert resp.status_code == 200
        assert DEFAULT_MARKUP in resp.text


async def test_admin_without_cookie_gets_default_selected(engine, test_admin):
    async with make_client(engine, test_admin) as client:
        resp = await client.get("/settings")
    assert resp.status_code == 200
    assert SWITCHER in resp.text
    assert DEFAULT_MARKUP in resp.text
    assert 'value="late-dark" selected' in resp.text


async def test_admin_who_picked_classic_gets_classic(engine, test_admin):
    test_admin.look_choice = "classic"
    async with make_client(engine, test_admin) as client:
        resp = await client.get("/settings")
    assert resp.status_code == 200
    assert "data-look=" not in resp.text
    assert STYLESHEET not in resp.text
    assert 'value="classic" selected' in resp.text


async def test_admin_with_look_gets_look_layer(engine, test_admin):
    test_admin.look_choice = "annotated-dark"
    async with make_client(engine, test_admin) as client:
        resp = await client.get("/settings")
    assert resp.status_code == 200
    assert 'data-look="annotated" data-shade="dark"' in resp.text
    assert STYLESHEET in resp.text
    assert 'value="annotated-dark" selected' in resp.text


async def test_admin_cookie_flows_through_real_auth(engine, test_admin):
    async with make_cookie_client(engine) as client:
        client.cookies.set("session", create_session_token(test_admin.id))
        client.cookies.set(LOOK_COOKIE, "twoink")
        resp = await client.get("/settings")
    app.dependency_overrides.clear()
    assert resp.status_code == 200
    assert 'data-look="twoink" data-shade="light"' in resp.text


async def test_look_stays_on_in_member_view_without_switcher(engine, test_admin):
    """Member view keeps the admin's look and hides the switcher."""
    test_admin.member_view = True
    test_admin.look_choice = "twoink"
    async with make_client(engine, test_admin) as client:
        resp = await client.get("/settings")
    assert resp.status_code == 200
    assert 'data-look="twoink"' in resp.text
    assert SWITCHER not in resp.text
