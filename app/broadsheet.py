"""Private reading copy of the owner's Broadsheet news editions.

Broadsheet (a separate program on the owner's Mac) builds an edition every few
days and PUTs its HTML and map image to /b/upload/<name> with a bearer token.
The files live in the broadsheet_files table, so redeploys keep them. Reading
them at /b/ needs a signed-in session whose email is BROADSHEET_READER_EMAIL;
anyone else gets a 404, as if the pages did not exist. Nothing in the club
site links here, and every response asks search engines not to index it.

Both settings empty (the default) switch the whole feature off: every /b/ path
answers 404.
"""

import hmac
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import BroadsheetFile, User

MAX_UPLOAD_BYTES = 5 * 1024 * 1024

# An edition page, or its map image: 2026-12-18.html, 2026-12-18-map.jpg
NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(\.html|-map\.(png|jpg))$")

CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".png": "image/png", ".jpg": "image/jpeg"}

NO_INDEX = {"X-Robots-Tag": "noindex, nofollow, noarchive"}


def content_type(name: str) -> str:
    return CONTENT_TYPES[name[name.rfind(".") :]]


def upload_allowed(authorization: str | None) -> bool:
    """True if the header carries the configured upload token (constant-time)."""
    expected = settings.broadsheet_upload_token
    if not expected or not authorization or not authorization.startswith("Bearer "):
        return False
    return hmac.compare_digest(authorization[len("Bearer ") :].encode(), expected.encode())


def is_reader(user: User | None) -> bool:
    reader = settings.broadsheet_reader_email.strip().lower()
    return bool(reader) and user is not None and user.is_active and user.email.lower() == reader


async def save_file(db: AsyncSession, name: str, data: bytes) -> None:
    row = await db.get(BroadsheetFile, name)
    if row is None:
        db.add(BroadsheetFile(name=name, content_type=content_type(name), data=data))
    else:
        row.data = data
        row.content_type = content_type(name)
    await db.commit()


async def load_file(db: AsyncSession, name: str) -> BroadsheetFile | None:
    return await db.get(BroadsheetFile, name)


async def edition_names(db: AsyncSession) -> list[str]:
    """Edition pages, newest first."""
    rows = await db.execute(
        select(BroadsheetFile.name)
        .where(BroadsheetFile.name.like("%.html"))
        .order_by(BroadsheetFile.name.desc())
    )
    return [r[0] for r in rows]


def index_html(names: list[str]) -> str:
    items = (
        "".join(f'<li><a href="{n}">{n[:-5]}</a></li>' for n in names)
        or "<li>No editions yet.</li>"
    )
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="robots" content="noindex, nofollow"><title>Broadsheet</title>'
        "<style>body{font-family:Georgia,serif;max-width:32em;margin:2em auto;padding:0 1em}"
        "li{margin:.5em 0;font-size:1.2em}</style></head>"
        f"<body><h1>Broadsheet</h1><ul>{items}</ul></body></html>"
    )
