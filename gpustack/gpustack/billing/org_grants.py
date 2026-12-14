"""共享组织标识解析和已放行推理的短期计量回执。"""

from collections import OrderedDict
from datetime import timedelta
from threading import Lock
from time import monotonic
from typing import Optional

from sqlalchemy import delete
from sqlmodel import select
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

from gpustack import envs
from gpustack.api.exceptions import ForbiddenException
from gpustack.billing.schemas import BillingRequestOrgGrant, utc_now

_MAX_GRANTS = 16384
_request_grants: OrderedDict[tuple[int, int, str], float] = OrderedDict()
_lock = Lock()


def parse_strict_org_id(value: Optional[str]) -> Optional[int]:
    """只接受数据库整型范围内的 ASCII 正整数标识。"""
    if not value or len(value) > 10 or not value.isascii() or not value.isdecimal():
        return None
    org = int(value)
    return org if 0 < org <= 2**31 - 1 else None


def default_grant_ttl() -> int:
    """为推理时限和用量上报延迟预留授权回执有效期。"""
    return max(3600, int(envs.PROXY_TIMEOUT) + 600)


def record_authorized_org_grant(user_id, org_id, *, ttl=None, request_id=None) -> None:
    """暂存已授权归属，按请求标识隔离不同请求。"""
    rid = (request_id or "").strip()
    if (
        not rid
        or len(rid) > 255
        or user_id is None
        or org_id is None
        or user_id == org_id
    ):
        return
    key = (user_id, org_id, rid)
    with _lock:
        now = monotonic()
        _request_grants[key] = now + (default_grant_ttl() if ttl is None else ttl)
        _request_grants.move_to_end(key)
        if len(_request_grants) > _MAX_GRANTS:
            expired = [
                key for key, expires in _request_grants.items() if expires <= now
            ]
            for stale in expired:
                _request_grants.pop(stale)
            if len(_request_grants) > _MAX_GRANTS:
                _request_grants.popitem(last=False)


def has_authorized_org_grant(user_id, org_id, *, request_id=None) -> bool:
    """仅接受同一请求的未过期回执。"""
    rid = (request_id or "").strip()
    if not rid or len(rid) > 255:
        return False
    key = (user_id, org_id, rid)
    with _lock:
        if _request_grants.get(key, 0) > monotonic():
            _request_grants.move_to_end(key)
            return True
        _request_grants.pop(key, None)
        return False


def clear_authorized_org_grants() -> None:
    """清除进程内组织回执。"""
    with _lock:
        _request_grants.clear()


def require_org_grant_request_id(request_id: Optional[str]) -> str:
    """规范化跨组织网关请求的持久回执主键。"""
    rid = (request_id or "").strip()
    if not rid or len(rid) > 255:
        raise ForbiddenException(
            message="Valid x-request-id is required for cross-organization gateway requests",
            is_openai_exception=True,
        )
    return rid


def _missing_grants_table(error: Exception) -> bool:
    """仅忽略计费回执表不存在的驱动错误。"""
    original = error.orig
    args = getattr(original, "args", ())
    message = str(original).lower()
    if BillingRequestOrgGrant.__tablename__ not in message:
        return False
    return (
        getattr(original, "sqlstate", None) == "42P01"
        or getattr(original, "pgcode", None) == "42P01"
        or bool(args and args[0] == 1146)
        or "no such table" in message
    )


async def _write_request_grant(session, request_id, user_id, org_id, ttl):
    """在保存点内写入回执，仍有效的请求标识不能改绑。"""
    async with session.begin_nested():
        row = await session.get(
            BillingRequestOrgGrant,
            request_id,
            with_for_update=True,
            populate_existing=True,
        )
        now = utc_now()
        if row is None:
            row = BillingRequestOrgGrant(
                request_id=request_id, user_id=user_id, org_id=org_id, expires_at=now
            )
            session.add(row)
        elif row.request_id != request_id or (
            row.expires_at > now and (row.user_id, row.org_id) != (user_id, org_id)
        ):
            raise ForbiddenException(
                message="Request ID already has a different billing identity"
            )
        row.user_id = user_id
        row.org_id = org_id
        row.expires_at = now + timedelta(seconds=ttl)


async def persist_authorized_org_grant(
    session,
    user_id: Optional[int],
    org_id: Optional[int],
    request_id: Optional[str],
    *,
    ttl: Optional[int] = None,
) -> None:
    """同步保存通过网关校验的跨组织消费回执。"""
    if user_id is None or org_id is None or user_id == org_id:
        return
    rid = require_org_grant_request_id(request_id)
    lifetime = default_grant_ttl() if ttl is None else ttl
    try:
        try:
            await _write_request_grant(session, rid, user_id, org_id, lifetime)
        except IntegrityError:
            await _write_request_grant(session, rid, user_id, org_id, lifetime)
        await session.commit()
    except (OperationalError, ProgrammingError) as exc:
        if not _missing_grants_table(exc):
            raise
    record_authorized_org_grant(user_id, org_id, ttl=lifetime, request_id=rid)


async def has_persisted_org_grant(
    session, user_id: int, org_id: int, request_id: Optional[str]
) -> bool:
    """仅接受仍有效且请求、消费者、组织均一致的回执。"""
    request_id = (request_id or "").strip()
    if not request_id or len(request_id) > 255:
        return False
    try:
        async with session.begin_nested():
            result = await session.exec(
                select(BillingRequestOrgGrant.request_id).where(
                    BillingRequestOrgGrant.request_id == request_id,
                    BillingRequestOrgGrant.user_id == user_id,
                    BillingRequestOrgGrant.org_id == org_id,
                    BillingRequestOrgGrant.expires_at > utc_now(),
                )
            )
            return result.one_or_none() == request_id
    except (OperationalError, ProgrammingError) as exc:
        if not _missing_grants_table(exc):
            raise
        return False


async def purge_expired_org_grants(session) -> None:
    """清理超出授权时限的网关回执。"""
    try:
        async with session.begin_nested():
            await session.exec(
                delete(BillingRequestOrgGrant).where(
                    BillingRequestOrgGrant.expires_at <= utc_now()
                )
            )
        await session.commit()
    except (OperationalError, ProgrammingError) as exc:
        if not _missing_grants_table(exc):
            raise
