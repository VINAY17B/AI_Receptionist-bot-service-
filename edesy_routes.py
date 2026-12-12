"""Edesy voice endpoint. Edesy runs the call; each of its HTTP functions posts here
and gets back the text the agent speaks from. Same tools and data as the Vapi route."""
import asyncio
import hmac
import logging
import re

from fastapi import APIRouter, Header, HTTPException, Request

from config import env
import db
from vapi_routes import CLINIC_ID, NO_PHONE_NEEDED, SECRET, TEST_PHONE, TOOLS, _conversation, _hidden_number

log = logging.getLogger("edesy")
router = APIRouter()

EDESY_SECRET = env("EDESY_SECRET") or SECRET


def _value(v):
    """Edesy leaves a placeholder it could not fill as literal "{{name}}"; treat that as missing."""
    if isinstance(v, str):
        v = v.strip()
        if not v or (v.startswith("{{") and v.endswith("}}")):
            return None
    return v


def _e164(phone) -> str | None:
    """+919876543210 from "+91 98765 43210", "919876543210", "09876543210" or "9876543210"."""
    digits = re.sub(r"\D", "", str(phone or ""))
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        digits = "91" + digits
    return "+" + digits if len(digits) >= 11 else None


def run_tool(name: str, args: dict, phone: str | None) -> str:
    if name not in TOOLS:
        return "Unknown tool."
    if not db.clinic_has_access(CLINIC_ID):
        return "This assistant is currently unavailable. Tell the caller to phone the clinic directly."
    try:
        ctx = {"phone": phone, "clinic": db.get_clinic(CLINIC_ID),
               "conv_id": _conversation(phone) if phone else None}
        if not phone and name not in NO_PHONE_NEEDED:
            return _hidden_number(ctx["clinic"])
        return TOOLS[name](ctx, args)
    except Exception:
        log.exception("tool %s failed", name)
        return "Something went wrong. Apologise and offer to have staff call back."


@router.post("/edesy/{tool}")
async def edesy_tool(tool: str, request: Request, x_bot_secret: str | None = Header(None)):
    if not x_bot_secret or not hmac.compare_digest(x_bot_secret, EDESY_SECRET):
        raise HTTPException(status_code=403)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400)
    args = {k: v for k, v in ((k, _value(v)) for k, v in body.items()) if v is not None}
    phone = _e164(args.pop("phone", None)) or TEST_PHONE
    return {"result": await asyncio.to_thread(run_tool, tool, args, phone)}
