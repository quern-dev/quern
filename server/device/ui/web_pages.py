"""Choosing among the web pages an app shows, and the hint a miss gives
when the target may be inside one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from server.models import (
    InvalidDeviceRequestError,
    UIElement,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


_WEB_JS = "web-js"


class _WebPage:
    """The page a web call acts on, whichever Web Inspector reaches it: `send`
    one protocol message and get its reply (None when it did not answer), or
    read its `console` history (#713, #714)."""

    def __init__(self, send: Callable[[str, dict], Awaitable[dict | None]],
                 console: Callable[[], Awaitable[list[dict]]]) -> None:
        self.send = send
        self.console = console


async def _choose_web_page(
        apps: list[dict], pages_of: Callable[[str], Awaitable[list[dict]]],
        on_screen: Callable[[str, int], Awaitable[bool]], bundle_id: str | None,
        page_id: int | None) -> tuple[dict, dict]:
    """The app and page `evaluate_web_js` runs in (#713): `page_id` among the
    listed pages, or else the one page on screen. A refusal names the pages,
    so the caller can choose."""
    if bundle_id:
        apps = [a for a in apps if a.get("bundle_id") == bundle_id]
        if not apps:
            raise InvalidDeviceRequestError(
                f"{bundle_id} is not connected to the Web Inspector: it must be running, "
                "with an inspectable web view (isInspectable = true).", tool=_WEB_JS)
    listed = [(a, p) for a in apps for p in await pages_of(a["application_id"])]
    if page_id is not None:
        chosen = [(a, p) for a, p in listed if p.get("page_id") == page_id]
        if len(chosen) == 1:
            return chosen[0]
        if chosen:
            raise InvalidDeviceRequestError(
                f"page {page_id} is listed by several apps "
                f"({', '.join(str(a.get('bundle_id')) for a, _ in chosen)}); "
                "pass bundle_id too.", tool=_WEB_JS)
        raise InvalidDeviceRequestError(
            f"no page {page_id} is listed{_listing(listed)}. On a physical iPhone only "
            "pages on screen are listed: a Safari tab in the background does not "
            "answer.", tool=_WEB_JS)
    shown = [(a, p) for a, p in listed if await on_screen(a["application_id"], p["page_id"])]
    if len(shown) == 1:
        return shown[0]
    if not shown:
        raise InvalidDeviceRequestError(
            f"no web page is on screen{_listing(listed)}. An app's web view must set "
            "isInspectable = true to be listed.", tool=_WEB_JS)
    raise InvalidDeviceRequestError(
        f"several web pages are on screen{_listing(shown)}; pass page_id.", tool=_WEB_JS)


def _listing(pages: list[tuple[dict, dict]]) -> str:
    if not pages:
        return ""
    return " (listed: " + "; ".join(
        f"page_id {p.get('page_id')} in {a.get('bundle_id')}, {p.get('url')}"
        for a, p in pages) + ")"


def _page_fields(app: dict, page: dict) -> dict:
    return {"bundle_id": app.get("bundle_id"), "page_id": page.get("page_id"),
            "url": page.get("url"), "title": page.get("title")}


def _no_answer(page: dict, timeout: float) -> str:
    return (f"page {page.get('page_id')} ({page.get('url')}) did not answer within "
            f"{timeout:g} s. A script that waits on something that never comes -- a "
            "Promise that never settles, a loop -- holds the page; anything it changed "
            "before then stays changed.")


def _web_content_hint(elements: list[UIElement]) -> str | None:
    """Why a lookup may have missed: the screen is web content the
    accessibility tree cannot see, and `get_web_content` is what reads it.

    Said only on a sign the tree is blind here, so it is not noise on every
    miss. Two signs, both from the native tree (docs/proposals/
    webview-automation-approach.md): Safari is in front, or the tree has
    collapsed to a bare Application that still has its name and a real frame --
    a presented web modal. Measured on iOS 26.5: after get_web_content, a
    Safari field was found and typed into by label. A tree collapsed by a
    poisoned bridge (#66) has a null label and a 0x0 frame, and gets no hint:
    get_web_content would not help there. Pass the whole tree; a filtered list
    of one looks collapsed.
    """
    apps = [e for e in elements if e.type == "Application"]
    if not apps:
        return None
    app = apps[0]
    if (app.label or "") == "Safari":
        why = "Safari is in front"
    elif len(elements) == 1 and app.label and app.frame \
            and app.frame.get("width") and app.frame.get("height"):
        why = "the accessibility tree holds nothing but the app itself"
    else:
        return None
    return (
        f"This looks like web content ({why}), which the accessibility tree "
        "does not include. Call get_web_content to read the page; its elements "
        "can then be found by label."
    )
