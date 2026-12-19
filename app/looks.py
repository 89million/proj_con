"""Admin-only design previews ("looks") for the make-over mockups.

An admin can switch their own view of the real app between the make-over
directions to see how each one feels with real data. The choice lives in a
cookie, is ignored for anyone who isn't an admin, and changes only styling
(colors, type, edges, shadows) — never what a page does or shows. Members
always get the classic look.
"""

from typing import NamedTuple

LOOK_COOKIE = "look"


class Look(NamedTuple):
    key: str  # cookie value, e.g. "late-dark"
    family: str  # "late" | "twoink" | "annotated" — selects the CSS layer
    shade: str  # "light" | "dark"
    label: str  # what the switcher shows


LOOKS: dict[str, Look] = {
    look.key: look
    for look in (
        Look("late", "late", "light", "Late edition"),
        Look("late-dark", "late", "dark", "Late edition, Ink"),
        Look("twoink", "twoink", "light", "Two-ink"),
        Look("twoink-dark", "twoink", "dark", "Two-ink, Ink"),
        Look("annotated", "annotated", "light", "Annotated"),
        Look("annotated-dark", "annotated", "dark", "Annotated, Lamp"),
    )
}

# Google Fonts each family needs. Loaded only when an admin has a look on.
FONT_URLS = {
    "late": (
        "https://fonts.googleapis.com/css2?family=Gloock"
        "&family=IBM+Plex+Mono:wght@400;600&family=Libre+Franklin:wght@400..700&display=swap"
    ),
    "twoink": (
        "https://fonts.googleapis.com/css2?family=Gloock"
        "&family=IBM+Plex+Mono:wght@400;600&family=Libre+Franklin:wght@400..700&display=swap"
    ),
    "annotated": (
        "https://fonts.googleapis.com/css2?family=Caveat:wght@500;600"
        "&family=EB+Garamond:ital,wght@0,400..700;1,400..600"
        "&family=IBM+Plex+Mono:wght@400;500&display=swap"
    ),
}


def resolve(value: str | None) -> Look | None:
    """The Look a cookie value names, or None for classic/unknown values."""
    return LOOKS.get(value or "")
