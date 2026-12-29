"""The plain HTML frame shared by the key and plan pages."""

from __future__ import annotations

import html
from typing import Annotated

from fastapi.responses import HTMLResponse
from pydantic import Field

from app.billing.config import KEY_SAFETY

KEY_SAFETY_HTML = (
    '<p style="margin:22px 0 0;padding-top:14px;border-top:1px solid #eeece5;'
    'color:#5f5e5a;font-size:13px;">'
    + KEY_SAFETY.replace("X-API-Key", "<code>X-API-Key</code>")
    + "</p>"
)

BUTTON = (
    "display:inline-block;background:#0F6E56;color:#fff;border:0;padding:11px 22px;"
    "border-radius:6px;font-weight:600;font-size:15px;cursor:pointer;text-decoration:none;"
)
INPUT = (
    "width:100%;box-sizing:border-box;padding:11px;border:1px solid #d3d1c7;"
    "border-radius:6px;font-size:15px;margin-bottom:12px;"
)

KeyId = Annotated[int, Field(ge=0, le=2**31 - 1)]  # api_keys.id is an INTEGER

# For pages that show or act on someone's keys: kept out of caches, out of the
# address passed to other sites, and out of other sites' frames.
_PRIVATE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


def page(title: str, body_html: str, status: int = 200, private: bool = False) -> HTMLResponse:
    """`body_html` is trusted: escape anything that came from outside first."""
    document = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title></head>
<body style="margin:0;background:#f4f4f2;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif;color:#2c2c2a;">
<div style="max-width:560px;margin:48px auto;background:#fff;border:1px solid #e3e1d9;border-radius:10px;overflow:hidden;">
<div style="background:#0F6E56;padding:18px 26px;color:#fff;font-size:20px;font-weight:700;">LexicRo</div>
<div style="padding:26px;line-height:1.55;font-size:15px;">{body_html}</div></div></body></html>"""
    return HTMLResponse(document, status_code=status, headers=_PRIVATE if private else None)


def no_such_key() -> HTMLResponse:
    """The same answer for someone else's key as for one that does not exist."""
    return page("Key not found", f"""
    <p style="margin:0 0 18px;">There's no active key like that on your address.</p>
    <a href="/manage/keys" style="{BUTTON}">Back to your keys</a>""", 404, private=True)
