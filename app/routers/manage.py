"""Managing a key without ever asking for it.

    /upgrade       ask for a link by email; the answer is always the same
    /manage        the link: a button, because mail scanners open links
    /manage/keys   the address's keys, by prefix
    /manage/replace  a new secret for one of them
"""

from __future__ import annotations

import html
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import database, email as mail
from app.billing.config import public_base_url, require_billing
from app.key_replace import replace_key
from app.manage_session import (
    COOKIE, SESSION_SECONDS, LinkRequest, Session, can_upgrade, check_csrf, my_keys, open_session,
    request_link, require_session,
)
from app.middleware.rate_limit import client_ip
from app.pages import BUTTON, INPUT, KEY_SAFETY_HTML, KeyId, no_such_key, page

logger = logging.getLogger("lexicro.manage")

router = APIRouter(
    tags=["Manage"], include_in_schema=False, dependencies=[Depends(require_billing)]
)


@router.get("/upgrade")
async def upgrade_form():
    return page("Your LexicRo key", f"""
    <p style="margin:0 0 14px;">Upgrade your API key to 10,000 requests a day, or replace a
    lost one. Enter the email address you got the key with, and we'll send you a link.</p>
    <form method="post" action="/upgrade" style="margin:0;">
      <input type="email" name="email" required placeholder="you@example.com" style="{INPUT}">
      <button type="submit" style="{BUTTON}">Email me a link</button>
    </form>
    <p style="margin:16px 0 0;font-size:14px;">No key yet?
    <a href="{mail.FREE_KEY_FORM}">Get a free one first</a>.</p>
    {KEY_SAFETY_HTML}""", private=True)


@router.post("/upgrade")
async def send_link(request: Request, background: BackgroundTasks, email: str = Form("")):
    asked = await request_link(email, client_ip(request))
    # After the response, so its timing does not say whether there is a key.
    background.add_task(_send, asked)
    return page("Check your inbox", f"""
    <p style="margin:0 0 14px;">If that address has a key, we've sent a link. It works once,
    for one hour. It can take a minute to arrive, so check your spam folder too.</p>
    {KEY_SAFETY_HTML}""", private=True)


async def _send(asked: LinkRequest) -> None:
    try:
        if asked.kind == "link":
            await mail.send_manage_link(
                asked.email, f"{public_base_url()}/manage?token={asked.token}"
            )
        elif asked.kind == "no_key":
            await mail.send_no_key(asked.email)
    except Exception:
        logger.exception("could not send a %s email", asked.kind)


def _dead_link():
    return page("Link expired", f"""
    <p style="margin:0 0 18px;">This link has expired or has already been used.</p>
    <a href="/upgrade" style="{BUTTON}">Get a new link</a>""", 410, private=True)


@router.get("/manage")
async def open_link(token: str = ""):
    if not token:
        return _dead_link()
    return page("Your LexicRo keys", f"""
    <p style="margin:0 0 18px;">Continue to your LexicRo API keys.</p>
    <form method="post" action="/manage" style="margin:0;">
      <input type="hidden" name="token" value="{html.escape(token)}">
      <button type="submit" style="{BUTTON}">Continue</button>
    </form>""", private=True)


@router.post("/manage")
async def use_link(token: str = Form("")):
    session = await open_session(token)
    if session is None:
        return _dead_link()
    response = RedirectResponse("/manage/keys", status_code=303)
    response.set_cookie(
        COOKIE, session, max_age=SESSION_SECONDS, path="/",
        httponly=True, secure=True, samesite="lax",
    )
    return response


@router.get("/manage/keys")
async def your_keys(session: Session = Depends(require_session)):
    async with database.BillingSessionLocal() as db:
        keys = await my_keys(db, session.email)
    listed = "".join(_key_html(k) for k in keys) or "<p>You have no active keys.</p>"
    return page("Your keys", f"""
    <p style="margin:0 0 14px;">Keys for <strong>{html.escape(session.email)}</strong></p>
    {listed}{KEY_SAFETY_HTML}""", private=True)


def _key_html(key) -> str:
    plan = (key.tier or "free").capitalize()
    lines = [f"{html.escape(plan)}, {key.daily_limit:,} requests a day"]
    if key.paid_until:
        when = f"{key.paid_until.day} {key.paid_until:%B %Y}"
        if key.cancel_at_period_end:
            lines.append(f"Cancelled. Ends on {when}, and then the key goes back to free")
        else:
            lines.append(f"Paid until {when}")
    if key.status == "past_due":
        lines.append("Your last payment failed. Stripe will try again")
    actions = []
    if can_upgrade(key):
        actions.append(f'<a href="/manage/upgrade?key={key.id}">Upgrade to 10,000 a day</a>')
    actions.append(f'<a href="/manage/replace?key={key.id}">Replace key</a>')
    cancel = ""
    if key.stripe_subscription_id and not key.cancel_at_period_end:
        cancel = (
            '<p style="margin:8px 0 0;color:#5f5e5a;font-size:13px;">To cancel, sign in at '
            '<a href="https://link.com">link.com</a> with the email address you paid with, or '
            'write to <a href="mailto:contact@lexicro.com">contact@lexicro.com</a>. '
            "You keep the plan until the end of the period you've paid for.</p>"
        )
    return (
        '<div style="border:1px solid #e3e1d9;border-radius:6px;padding:14px;margin-bottom:12px;">'
        f"<code>{html.escape(key.key_prefix or '')}…</code><br>"
        + "<br>".join(lines)
        + f'<p style="margin:8px 0 0;">{" &nbsp; ".join(actions)}</p>{cancel}</div>'
    )


@router.get("/manage/replace")
async def confirm_replace(key: KeyId = 0, session: Session = Depends(require_session)):
    async with database.BillingSessionLocal() as db:
        found = await my_keys(db, session.email, key)
    if not found:
        return no_such_key()
    return page("Replace key", f"""
    <p style="margin:0 0 14px;">Replace <code>{html.escape(found[0].key_prefix or "")}…</code>
    with a new key?</p>
    <p style="margin:0 0 18px;"><strong>The old key stops working immediately.</strong>
    Your plan, your usage history and today's count move to the new one.</p>
    <form method="post" action="/manage/replace" style="margin:0;">
      <input type="hidden" name="key" value="{key}">
      <input type="hidden" name="csrf" value="{session.csrf}">
      <button type="submit" style="{BUTTON}">Replace key</button>
      &nbsp; <a href="/manage/keys">Keep it</a>
    </form>""", private=True)


@router.post("/manage/replace")
async def do_replace(
    background: BackgroundTasks, key: KeyId = Form(0), csrf: str = Form(""),
    session: Session = Depends(require_session),
):
    check_csrf(session, csrf)
    async with database.BillingSessionLocal() as db, db.begin():
        found = await my_keys(db, session.email, key)
        new = await replace_key(db, key, session.email) if found else None
    if new is None:
        return no_such_key()
    background.add_task(_tell_owner, session.email, found[0].key_prefix or "", new.key_prefix)
    return page("Your new API key", f"""
    <p style="margin:0 0 14px;">Here is your new API key. <strong>Copy it now, it is shown
    only once</strong> and can't be recovered. The old one no longer works.</p>
    <div style="font-family:ui-monospace,Menlo,Consolas,monospace;font-size:15px;
        background:#f4f4f2;border:1px solid #e3e1d9;border-radius:6px;padding:14px;
        word-break:break-all;">{new.secret}</div>
    <p style="margin:16px 0 0;"><a href="/manage/keys">Back to your keys</a></p>
    {KEY_SAFETY_HTML}""", private=True)


async def _tell_owner(to: str, old_prefix: str, new_prefix: str) -> None:
    try:
        await mail.send_key_replaced(to, old_prefix, new_prefix)
    except Exception:
        logger.exception("could not send a key-replaced email")
