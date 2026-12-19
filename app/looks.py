"""Site looks: the make-over designs layered over the classic templates.

Everyone gets DEFAULT_LOOK_KEY (signed out, members and admins alike). Admins
can switch their own view to any other look, or back to the original green
"classic" site, from the nav; the choice lives in a cookie that is ignored for
anyone who isn't an admin. Looks change only styling (colors, type, edges,
shadows), never what a page does or shows.

To put everyone back on the classic site, set DEFAULT_LOOK_KEY = None.
"""

from typing import NamedTuple

LOOK_COOKIE = "look"
CLASSIC = "classic"  # cookie value for an admin who picked the original site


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


DEFAULT_LOOK_KEY: str | None = "late-dark"


def resolve(value: str | None) -> Look | None:
    """The Look a cookie value names, or None for classic/unknown values."""
    return LOOKS.get(value or "")


def default_look() -> Look | None:
    """The look everyone gets unless an admin picked another (None = classic)."""
    return resolve(DEFAULT_LOOK_KEY)


def look_for(is_admin: bool, choice: str | None) -> Look | None:
    """The look to render. Members always get the default; an admin gets
    what they picked ("classic" = the original site), else the default."""
    if is_admin:
        if choice == CLASSIC:
            return None
        picked = resolve(choice)
        if picked is not None:
            return picked
    return default_look()
