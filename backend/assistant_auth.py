"""
Keys of the assistant API (SP-2859, api/assistant.py): the owner's own AI assistant reads the plan, the
sync state and the season, and — with the other key — answers a held plan change or adds / edits a race.

  * two kinds, one live key of each: `trcar_…` reads (GET), `trcaw_…` writes (POST / PATCH). Neither does
    the other's part (403 SCOPE)
  * made on the 設定頁 (進階設定 › AI 助理), shown once; only its SHA-256 is stored (assistant_keys, 256
    random bits). Making a new one revokes the old one of that kind; no expiry
  * the owner only: nobody else can make one, and a key only ever opens the owner's tenant
  * sent as `X-TRC-Assistant-Token`, else `Authorization: Bearer` (a password proxy in front uses
    Authorization up). Never a cookie, never the query string
  * good for /api/assistant/* and nothing else: a request that carries one anywhere else is refused before
    it reaches the app, whatever else it carries (tenancy_mw.TenancyMiddleware)
  * limits: per key a minute, failed authentications per IP (then the IP's failures are refused)
  * every call that reaches a write endpoint is one assistant_log row, refused ones too
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import secrets as _secrets
from dataclasses import dataclass, field
from typing import Optional

from fastapi import Depends, HTTPException, Request
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend import tenancy
from backend.db.database import get_db
from backend.db.models import AssistantKey, AssistantLog
from backend.security import ratelimit as RL

log = logging.getLogger("backend.assistant_auth")

READ, WRITE = "read", "write"
KINDS = (READ, WRITE)
PREFIX = {READ: "trcar_", WRITE: "trcaw_"}
HEADER = "x-trc-assistant-token"
CLIENT = "assistant"                              # accounts.db api_tokens.client (sign-in mode)
SCOPE = {READ: "assistant:read", WRITE: "assistant:write"}

TOKEN_BUCKET = RL.Buckets(rate=60, per=60)        # calls per key per minute
CALL_GATE = RL.Gate(n=2, wait_s=10.0)             # concurrent calls (each may read the Dataset)
FAIL_BUCKET = RL.Buckets(rate=10, per=600)        # failed authentications per IP (10 per 10 min)
FAIL_BLOCK_S = 600
LOG_KEEP = 500
LOG_SHOW = 10
_BLOCKED: dict = {}


def reset_limits() -> None:
    """Tests: forget the buckets, the gate and the blocked IPs."""
    global CALL_GATE
    TOKEN_BUCKET.reset()
    FAIL_BUCKET.reset()
    _BLOCKED.clear()
    CALL_GATE = RL.Gate(n=CALL_GATE.n, wait_s=CALL_GATE.wait_s)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _now() -> dt.datetime:
    return dt.datetime.utcnow()


def _iso(t: Optional[dt.datetime]) -> Optional[str]:
    return None if t is None else t.replace(microsecond=0).isoformat() + "Z"


def kind_of(token: str) -> Optional[str]:
    return next((k for k, p in PREFIX.items() if token.startswith(p)), None)


def token_from_headers(headers) -> Optional[str]:
    """X-TRC-Assistant-Token first, else Authorization: Bearer; only a well-formed assistant key."""
    val = (headers.get(HEADER) or "").strip()
    if not val:
        scheme, _, rest = (headers.get("authorization") or "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        val = rest.strip()
    return val if kind_of(val) is not None and 20 <= len(val) <= 200 else None


def _blocked(ip: str) -> bool:
    until = _BLOCKED.get(ip)
    if until is None:
        return False
    if until > RL.clock():
        return True
    _BLOCKED.pop(ip, None)
    return False


def failed(ip: str) -> int:
    """Count a failed authentication from `ip`: the status to answer (401, or 429 once blocked)."""
    if _blocked(ip):
        return 429
    if not FAIL_BUCKET.take(ip):
        _BLOCKED[ip] = RL.clock() + FAIL_BLOCK_S
        log.warning("assistant API: an IP blocked for %d min after repeated failed keys", FAIL_BLOCK_S // 60)
        return 429
    return 401


# ---------------------------------------------------------------------------- the owner's keys

def view(r: AssistantKey) -> dict:
    return {"kind": r.kind, "prefix": r.prefix, "created_at": _iso(r.created_at), "last_used_at": _iso(r.last_used_at)}


async def live(db: AsyncSession) -> dict:
    """{read: view | None, write: view | None}: the keys that work now."""
    rows = (await db.execute(select(AssistantKey).where(AssistantKey.revoked_at.is_(None))
                             .order_by(AssistantKey.id))).scalars().all()
    by = {r.kind: view(r) for r in rows}
    return {k: by.get(k) for k in KINDS}


async def create(db: AsyncSession, kind: str) -> str:
    """A new key of `kind` (returned once); the one before stops working. Who may (the owner) is the
    caller's check."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {list(KINDS)}")
    raw = _secrets.token_urlsafe(32)
    token = PREFIX[kind] + raw
    old = await _live_hashes(db, kind)
    now = _now()
    await db.execute(update(AssistantKey).where(AssistantKey.kind == kind, AssistantKey.revoked_at.is_(None))
                     .values(revoked_at=now))
    db.add(AssistantKey(kind=kind, prefix=PREFIX[kind] + raw[:4], token_hash=hash_token(token), created_at=now))
    await db.commit()
    _unregister(old)
    _register(kind, hash_token(token))
    return token


async def revoke(db: AsyncSession, kind: str) -> int:
    """Stop the live key of `kind`; how many were stopped."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {list(KINDS)}")
    old = await _live_hashes(db, kind)
    if old:
        await db.execute(update(AssistantKey).where(AssistantKey.kind == kind, AssistantKey.revoked_at.is_(None))
                         .values(revoked_at=_now()))
        await db.commit()
    _unregister(old)
    return len(old)


async def _live_hashes(db: AsyncSession, kind: str) -> list:
    return list((await db.execute(select(AssistantKey.token_hash).where(
        AssistantKey.kind == kind, AssistantKey.revoked_at.is_(None)))).scalars().all())


# ---------------------------------------------------------------------------- accounts.db (sign-in mode)

def _user_id() -> Optional[int]:
    """The accounts.db user of the current tenant in sign-in mode, else None (weight_auth._user_id's rule)."""
    from backend import accounts
    if not accounts.enabled():
        return None
    from backend.accounts import login as LG
    u = LG.current_user()
    if u is not None:
        return int(u.id)
    return 1 if tenancy.current().id == "owner" else None


def _register(kind: str, token_hash: str) -> None:
    """Sign-in mode: the key's hash in accounts.db, so the login gate knows it."""
    uid = _user_id()
    if uid is None:
        return
    from backend.accounts import store
    store.register_token_hash(uid, CLIENT, [SCOPE[kind]], token_hash)


def _unregister(hashes: list) -> None:
    uid = _user_id()
    if uid is None or not hashes:
        return
    from backend.accounts import store
    store.revoke_token_hashes(uid, hashes)


# ---------------------------------------------------------------------------- the log of the writes

async def record(db: AsyncSession, ctx: "Ctx", action: str, ref, detail: dict, status: int) -> None:
    db.add(AssistantLog(at=_now(), key_id=ctx.key_id, key_prefix=ctx.prefix, action=action[:16],
                        ref=None if ref is None else str(ref)[:80],
                        detail_json=json.dumps(detail, ensure_ascii=False, default=str)[:4000], status=int(status)))
    await db.flush()
    top = (await db.execute(select(func.max(AssistantLog.id)))).scalar_one() or 0
    if top > LOG_KEEP:
        await db.execute(delete(AssistantLog).where(AssistantLog.id <= top - LOG_KEEP))
    await db.commit()


async def log_rows(db: AsyncSession, n: int = LOG_SHOW) -> list[dict]:
    rows = (await db.execute(select(AssistantLog).order_by(AssistantLog.id.desc()).limit(n))).scalars().all()
    out = []
    for r in rows:
        try:
            detail = json.loads(r.detail_json or "{}")
        except ValueError:                        # cut at 4,000 characters
            detail = {}
        out.append({"id": r.id, "at": _iso(r.at), "key": r.key_prefix, "action": r.action, "ref": r.ref,
                    "detail": detail, "status": r.status})
    return out


# ---------------------------------------------------------------------------- the gate of /api/assistant/*

@dataclass
class Ctx:
    key_id: int
    kind: str
    prefix: str
    logged: bool = field(default=False)


def _err(status: int, code: str, headers: Optional[dict] = None) -> HTTPException:
    return HTTPException(status, {"code": code}, headers=headers)


def _failure(ip: str, code: str) -> HTTPException:
    st = failed(ip)
    if st == 429:
        return _err(429, "BLOCKED", {"Retry-After": str(FAIL_BLOCK_S)})
    return _err(401, code, {"WWW-Authenticate": "Bearer"})


def need(kind: str):
    """A dependency: a live key of `kind`. 404 outside the owner's app, 401 missing / unknown / revoked, 403
    the other kind's key, 429 over the limit, 503 while CALL_GATE is busy (its slot is released after)."""
    async def dep(request: Request, db: AsyncSession = Depends(get_db)):
        if tenancy.demo_mode() or not tenancy.is_owner():
            raise HTTPException(404, "Not Found")
        ip = RL.client_ip(request.scope)
        tok = token_from_headers(request.headers)
        if tok is None:
            raise _failure(ip, "TOKEN_MISSING")
        r = (await db.execute(select(AssistantKey).where(AssistantKey.token_hash == hash_token(tok)))).scalar_one_or_none()
        if r is None or r.revoked_at is not None:
            raise _failure(ip, "TOKEN_INVALID" if r is None else "TOKEN_REVOKED")
        if not TOKEN_BUCKET.take(str(r.id)):
            raise _err(429, "RATE_LIMITED", {"Retry-After": "60"})
        if r.kind != kind:
            raise _err(403, "SCOPE")
        ctx = Ctx(key_id=r.id, kind=r.kind, prefix=r.prefix)
        r.last_used_at = _now()
        await db.commit()
        gate = CALL_GATE
        if not await gate.acquire():
            raise _err(503, "BUSY", {"Retry-After": "10"})
        try:
            yield ctx
        finally:
            gate.release()
    return dep
