"""预算评估、去重告警、SSRF 防护 Webhook 通知与消费硬拦截守卫模块。"""

import asyncio
import ipaddress
import os
import socket
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from time import monotonic
from types import SimpleNamespace
from typing import Optional
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from gpustack.api.exceptions import (
    ForbiddenException,
    HTTPException as GPUStackHTTPException,
    ServiceUnavailableException,
)
from gpustack.api.tenant import resolve_tenant_context
from gpustack.billing.engine import (
    accumulate_billing_amount,
    allocation_route_target,
    convert,
    facts,
    first_billing_day,
    historical_usage_watermark,
    settings,
    shares,
)
from gpustack.billing.org_grants import (
    parse_strict_org_id,
    persist_authorized_org_grant,
)
from gpustack.billing.schemas import (
    BillingBudget,
    BillingBudgetAlert,
    BillingSettings,
    Report,
    utc_now,
)
from gpustack.schemas.api_keys import ApiKey
from gpustack.schemas.principals import Principal, PrincipalType
from gpustack.utils.rollup_tz import resolve_rollup_tz


async def validate_and_resolve_webhook_url(url: str) -> tuple[str, list[str]]:
    """校验 Webhook URL 协议与凭据并解析 DNS，拦截内网、回环及保留地址。"""
    allow_private = (
        os.getenv("GPUSTACK_BILLING_ALLOW_PRIVATE_WEBHOOKS", "").lower() == "true"
    )
    try:
        parsed = urlsplit(url)
        schemes = ("http", "https") if allow_private else ("https",)
        if parsed.scheme not in schemes or not parsed.hostname:
            raise ValueError()
        if parsed.username is not None or parsed.password is not None:
            raise ValueError()
        target = httpx.URL(url)
        host = target.raw_host.decode("ascii")
        port = target.port or (443 if parsed.scheme == "https" else 80)
        entries = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=5,
        )
        addresses = sorted({entry[4][0] for entry in entries})
        if not addresses:
            raise ValueError()
        if not allow_private:
            for ip in addresses:
                address = ipaddress.ip_address(ip)
                if (
                    not address.is_global
                    or address.is_multicast
                    or address.is_reserved
                    or getattr(address, "ipv4_mapped", None)
                ):
                    raise ValueError()
        return host, addresses
    except (ValueError, OSError, httpx.InvalidURL) as exc:
        raise HTTPException(422, "Invalid webhook address") from exc


async def validate_webhook(url: str) -> None:
    """校验预算配置中的 Webhook 地址合法性与网络可达性安全边界。"""
    await validate_and_resolve_webhook_url(url)


async def notify(alert, url: str) -> None:
    """发送前实时重校验 DNS，并以流式方式校验状态码投递告警，防止大响应体 OOM。"""
    try:
        async with asyncio.timeout(5):
            host, addresses = await validate_and_resolve_webhook_url(url)
            target = httpx.URL(url)
            # 连接经验证的 IP，同时保留 TLS 主机名校验和 HTTP Host。
            pinned = target.copy_with(host=addresses[0])
            authority = target.netloc.decode("ascii")
            payload = {
                "budget_id": alert.budget_id,
                "period_key": alert.period_key,
                "threshold_percent": alert.threshold_percent,
                "current_spend": str(alert.current_spend),
                "limit_amount": str(alert.limit_amount),
                "currency": alert.currency,
            }
            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=5.0
            ) as client:
                async with client.stream(
                    "POST",
                    pinned,
                    headers={"Host": authority},
                    extensions={"sni_hostname": host},
                    json=payload,
                ) as response:
                    response.raise_for_status()
        alert.webhook_status = "sent"
    except (httpx.HTTPError, ValueError, OSError, HTTPException):
        alert.webhook_status = "failed"
        alert.webhook_error = "Webhook delivery failed"


def local_today():
    """按系统配置的汇总时区返回当前本地日期。"""
    return utc_now().astimezone(resolve_rollup_tz()).date()


def sealed_historical_end(now=None, tz=None) -> date:
    """取得结束时间已满 48 小时的最后一个完整计量日。"""
    return ((now or utc_now()) - timedelta(hours=48)).astimezone(
        tz or resolve_rollup_tz()
    ).date() - timedelta(days=1)


def period(kind):
    """根据预算周期类型返回起始日期与去重用周期键。"""
    today = local_today()
    if kind == "monthly":
        return today.replace(day=1), today.strftime("%Y-%m")
    if kind == "weekly":
        return today - timedelta(days=today.weekday()), today.strftime("%G-W%V")
    if kind == "daily":
        return today, today.isoformat()
    return date.min, "total"


async def scoped_facts(session, report, scope, scope_id, org_id):
    """按预算或账单的作用域加载并拆分对应消费实体的计费事实。"""
    if scope == "user":
        if org_id is not None and org_id == scope_id:
            # 个人账单或个人预算仅汇集本人消费及兼容旧 NULL 消费主体记录。
            dimensions = {"user": scope_id, "personal_consumer": scope_id}
        elif org_id is not None:
            dimensions = {"organization": org_id, "user": scope_id}
        else:
            # 平台管理员全局态用户账单汇总该用户跨组织的全部消费。
            dimensions = {"user": scope_id}
    else:
        dimensions = {"organization": org_id} if org_id is not None else {}
        if scope not in ("platform", "project"):
            dimensions[scope] = scope_id
    data = await facts(session, report, dimensions=dimensions)
    if scope == "project":
        return [
            dict(f, amount=f["amount"] * p / 100, share_percent=p, project=project)
            for project, f, p in await shares(session, data)
            if project == scope_id
        ]
    return data


async def _budget_amount(session, budget, start, end):
    """分块计算预算区间内以系统币种计量的消费总额。"""
    if start > end:
        return Decimal(0)
    if start == date.min:
        first_day = await first_billing_day(session, resolve_rollup_tz())
        if first_day is None:
            return Decimal(0)
        start = first_day

    async def load_facts(first, last):
        return await scoped_facts(
            session,
            Report(start_date=first, end_date=last),
            budget.scope_type,
            budget.scope_id,
            budget.owner_principal_id,
        )

    return await accumulate_billing_amount(start, end, load_facts)


async def budget_status(
    session, b, *, historical_spend=None, today=None, hot_start=None
):
    """计算预算实时状态，支持合并已封存历史与热窗口消费。"""
    start, key = period(b.period_type)
    today = today or local_today()
    if historical_spend is not None:
        start = hot_start or today - timedelta(days=1)
    amount = await _budget_amount(session, b, start, today)
    cfg = await settings(session)
    spend = convert(
        amount + (historical_spend or Decimal(0)),
        cfg.currency,
        b.currency,
        cfg.usd_to_cny_rate,
    )
    percent = spend * 100 / b.limit_amount
    status = (
        "exceeded"
        if percent >= 100
        else "warning" if any(percent >= t for t in b.alert_thresholds) else "normal"
    )
    return dict(
        current_spend=spend,
        usage_percent=percent,
        remaining_amount=b.limit_amount - spend,
        status=status,
        current_period_key=key,
    )


def _budget_snapshot_matches(live, snap) -> bool:
    """在行锁内校验预算实时配置（含限额、币种、阈值及目标）是否未发生并发变动。"""
    return (
        live is not None
        and live.enabled
        and live.target_version == snap.target_version
        and live.webhook_url == snap.webhook_url
        and live.limit_amount == snap.limit_amount
        and live.currency == snap.currency
        and tuple(live.alert_thresholds) == snap.alert_thresholds
    )


async def _record_triggered_alerts(session, snap, state, triggered):
    """加行锁复核预算全量配置快照与启用状态后，幂等落库不可变告警快照。"""
    stmt = (
        select(BillingBudget)
        .where(BillingBudget.id == snap.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    live = (await session.exec(stmt)).first()
    if not _budget_snapshot_matches(live, snap):
        # 评估期间预算配置或目标发生并发变更时，主动回滚释放行锁并放弃写入混杂告警。
        await session.rollback()
        return []
    pending = []
    for threshold in sorted(triggered):
        alert = BillingBudgetAlert(
            budget_id=live.id,
            budget_target_version=live.target_version,
            scope_type=live.scope_type,
            scope_id=live.scope_id,
            budget_name=live.name,
            owner_principal_id=live.owner_principal_id,
            period_key=state["current_period_key"],
            threshold_percent=threshold,
            current_spend=state["current_spend"],
            limit_amount=live.limit_amount,
            currency=live.currency,
            webhook_status="pending" if live.webhook_url else "none",
        )
        try:
            async with session.begin_nested():
                session.add(alert)
                await session.flush()
        except IntegrityError:
            continue
        pending.append((alert, live.webhook_url))
    await session.commit()
    return pending


async def evaluate(session, budgets):
    """评估启用预算列表并利用四列唯一键在同目标版本同周期同阈值下去重生成告警。"""
    snapshots = [(b.model_dump(), BudgetSnapshot.from_budget(b)) for b in budgets]
    states = []
    created = 0
    for payload, snap in snapshots:
        state = await budget_status(session, snap)
        states.append({**payload, **state})
        if not payload["enabled"]:
            continue
        triggered = {t for t in snap.alert_thresholds if t <= state["usage_percent"]}
        if not triggered:
            continue
        deliveries = await _record_triggered_alerts(session, snap, state, triggered)
        created += len(deliveries)
        for alert, webhook_url in deliveries:
            if webhook_url:
                await notify(alert, webhook_url)
                await session.commit()
    return dict(triggered=created, new_alerts=created, items=states)


_UNSET = object()


@dataclass(frozen=True)
class BudgetSnapshot:
    """用于进程内硬预算缓存及告警评估的不可变预算配置快照。"""

    id: int
    name: str
    scope_type: str
    scope_id: Optional[int]
    owner_principal_id: Optional[int]
    period_type: str
    currency: str
    limit_amount: Decimal
    alert_thresholds: tuple[int, ...]
    target_version: int = 1
    webhook_url: Optional[str] = None

    @classmethod
    def from_budget(cls, budget: BillingBudget):
        """从数据库 ORM 预算模型提取不可变快照。"""
        return cls(
            id=budget.id,
            name=budget.name,
            scope_type=budget.scope_type,
            scope_id=budget.scope_id,
            owner_principal_id=budget.owner_principal_id,
            period_type=budget.period_type,
            currency=budget.currency,
            limit_amount=budget.limit_amount,
            alert_thresholds=tuple(budget.alert_thresholds),
            target_version=getattr(budget, "target_version", 1),
            webhook_url=budget.webhook_url,
        )


async def _verified_consumer_org(session, request, user, raw_org):
    """校验显式消费组织的 ID、启用状态及调用者成员资格。"""
    org_id = parse_strict_org_id(raw_org)
    if org_id is None or user is None or user.kind != PrincipalType.USER:
        raise ForbiddenException(message="Invalid organization context")
    ctx = await resolve_tenant_context(
        request, user, x_organization_id=str(org_id), session=session
    )
    if ctx.current_principal_id != org_id:
        raise ForbiddenException(message="Invalid organization context")
    if org_id != user.id:
        org = await Principal.one_by_id(session, org_id)
        if org is None or not org.is_active:
            raise ForbiddenException(message="Inactive organization")
    return org_id


async def _config_version(session) -> int:
    """读取计费配置版本，用于识别其他进程提交的变更。"""
    return (
        await session.exec(
            select(BillingSettings.config_version).where(BillingSettings.id == 1)
        )
    ).one()


class BudgetGuard:
    """带 15 秒 TTL、按预算粒度加锁与代际冲突重试的实时消费硬预算守卫。"""

    def __init__(self):
        """初始化内存状态锁、按预算粒度锁表与缓存代际版本号。"""
        self._ratios = {}
        self._spend_ratios = {}
        self._budgets = None
        self._deadline = 0.0
        self._generation = 0
        self._local_day = None
        self._historical_spend: dict[tuple[int, date, int, str], Decimal] = {}
        self._state_lock = asyncio.Lock()
        self._refresh_lock = asyncio.Lock()
        self._db_config_version = None
        self._sealed_end = None
        self._historical_watermark = None
        self._budget_locks = {}

    def invalidate(self) -> None:
        """清空硬预算缓存并递增代际号，确保预算或配置变更后立即生效。"""
        self._ratios.clear()
        self._spend_ratios.clear()
        self._budgets = None
        self._deadline = 0.0
        self._generation += 1
        self._historical_spend.clear()
        if len(self._budget_locks) > 4096:
            idle_ids = [
                bid for bid, lock in self._budget_locks.items() if not lock.locked()
            ]
            for bid in idle_ids:
                self._budget_locks.pop(bid, None)

    async def _ensure_budget_window(self, session):
        """刷新硬预算快照，并根据数据库配置版本失效历史基线。"""
        async with self._refresh_lock:
            today = local_today()
            if self._local_day == today and monotonic() < self._deadline:
                return self._generation, self._budgets
            generation = self._generation
            version = await _config_version(session)
            stmt = select(BillingBudget).where(
                BillingBudget.enabled, BillingBudget.hard_limit_enabled
            )
            loaded = tuple(
                BudgetSnapshot.from_budget(b) for b in (await session.exec(stmt)).all()
            )
            tz = resolve_rollup_tz()
            sealed_end = sealed_historical_end(tz=tz)
            watermark = (
                await historical_usage_watermark(session, sealed_end, tz)
                if any(b.period_type == "total" for b in loaded)
                else None
            )
            async with self._state_lock:
                if generation != self._generation:
                    return generation, loaded
                if (
                    self._db_config_version != version
                    or self._local_day != today
                    or self._sealed_end != sealed_end
                    or self._historical_watermark != watermark
                ):
                    self.invalidate()
                self._db_config_version = version
                self._local_day = today
                self._sealed_end = sealed_end
                self._historical_watermark = watermark
                self._ratios.clear()
                self._spend_ratios.clear()
                self._budgets = loaded
                self._deadline = monotonic() + 15
                return self._generation, loaded

    async def _ratio_for_budget(self, session, budget: BudgetSnapshot, generation: int):
        """按单条预算 ID 加锁计算消耗比例，避免慢预算阻塞无关租户推理请求。"""
        async with self._state_lock:
            if generation == self._generation and budget.id in self._spend_ratios:
                return self._spend_ratios[budget.id], True
            lock = self._budget_locks.setdefault(budget.id, asyncio.Lock())
        async with lock:
            async with self._state_lock:
                if generation == self._generation and budget.id in self._spend_ratios:
                    return self._spend_ratios[budget.id], True
            ratio = await self._compute_ratio(session, budget, generation)
            version = await _config_version(session)
            async with self._state_lock:
                if version != self._db_config_version:
                    self.invalidate()
                    return ratio, False
                if generation == self._generation and self._local_day == local_today():
                    self._spend_ratios[budget.id] = ratio
                    return ratio, True
                return ratio, False

    async def _compute_ratio(self, session, budget, generation):
        """总计预算实时查询尚未封存的计量日，其余周期直接计算实时金额。"""
        if budget.period_type != "total":
            return (await budget_status(session, budget))["usage_percent"]
        today = local_today()
        sealed_end = self._sealed_end
        key = (budget.id, sealed_end, self._db_config_version, budget.currency)
        history = self._historical_spend.get(key)
        if history is None:
            history = await _budget_amount(session, budget, date.min, sealed_end)
            if generation == self._generation and today == self._local_day:
                self._historical_spend[key] = history
        state = await budget_status(
            session,
            budget,
            historical_spend=history,
            today=today,
            hot_start=sealed_end + timedelta(days=1),
        )
        return state["usage_percent"]

    async def _ratios_for(
        self, session, identity, model_name, resource_category, exact, api_key_org
    ):
        """查询或计算当前主体命中的硬预算消耗比例集合，代际冲突耗尽时 Fail-Closed 报错。"""
        key = (*identity, model_name, resource_category, exact, api_key_org)
        if (
            self._local_day == local_today()
            and monotonic() < self._deadline
            and key in self._ratios
        ):
            return self._ratios[key]
        for _ in range(5):
            generation, budgets = await self._ensure_budget_window(session)
            async with self._state_lock:
                if generation != self._generation:
                    continue
                if key in self._ratios:
                    return self._ratios[key]
            ratios, matched_gen = await self._evaluate(
                session,
                budgets,
                identity,
                model_name,
                resource_category,
                exact,
                api_key_org,
                generation,
            )
            async with self._state_lock:
                if matched_gen and generation == self._generation:
                    if len(self._ratios) < 4096:
                        self._ratios[key] = ratios
                    return ratios
        raise ServiceUnavailableException(
            message="Billing budget state is refreshing; please retry",
            is_openai_exception=True,
        )

    async def _matching_project_ids(
        self, session, budgets, identity, model_name, resource_category, exact
    ):
        """解析请求按分摊口径命中的项目 ID 集合，非 Token 资源不继承 API Key 分摊。"""
        if not exact or not any(b.scope_type == "project" for b in budgets):
            return set()
        user_id, api_key_id, organization = identity
        # 算力与存储计量事实不含 api_key 维度，保持 api_key=None 防止管理密钥抢占资源项目。
        fact = dict(
            api_key=api_key_id if resource_category == "llm_token" else None,
            user=user_id,
            organization=organization,
            model=model_name,
            resource_category=resource_category,
        )
        if resource_category == "llm_token" and model_name:
            fact["model_route_id"], fact["route_allocation_keys"] = (
                await allocation_route_target(session, model_name)
            )
        return {project for project, _, _ in await shares(session, [fact])}

    @staticmethod
    def _budget_matches(
        budget, matching, assignments, organization, api_key_org
    ) -> bool:
        """判断单条硬预算规则是否命中当前请求对应的消费主体或调用密钥。"""
        if budget.scope_type == "api_key":
            return (
                budget.scope_id is not None
                and matching["api_key"] == budget.scope_id
                and budget.owner_principal_id in (None, api_key_org, organization)
            )
        if budget.owner_principal_id not in (None, organization):
            return False
        if budget.scope_type == "project":
            return budget.scope_id in assignments
        return matching[budget.scope_type] == budget.scope_id

    async def _evaluate(
        self,
        session,
        budgets,
        identity,
        model_name,
        resource_category,
        exact,
        api_key_org,
        generation,
    ):
        """匹配当前请求命中的硬预算并汇总各预算消耗比例。"""
        user_id, api_key_id, organization = identity
        if (
            user_id is None
            and api_key_id is None
            and organization is None
            and resource_category == "llm_token"
        ):
            budgets = tuple(b for b in budgets if b.scope_type == "platform")
        matching = {
            "organization": organization,
            "api_key": api_key_id,
            "user": user_id,
            "platform": None,
        }
        assignments = await self._matching_project_ids(
            session, budgets, identity, model_name, resource_category, exact
        )
        ratios = []
        all_fresh = True
        for b in budgets:
            if not self._budget_matches(
                b, matching, assignments, organization, api_key_org
            ):
                continue
            ratio, fresh = await self._ratio_for_budget(session, b, generation)
            ratios.append(ratio)
            if not fresh:
                all_fresh = False
        return tuple(ratios), all_fresh

    async def resolve_consumer_scope(self, session, request, user, api_key):
        """解析请求的实际消费组织主体 ID，避免直接信任未校验的组织请求头。"""
        if api_key is not None:
            return getattr(api_key, "owner_principal_id", None) or getattr(
                user, "id", None
            )
        org = request.headers.get("x-organization-id") if request is not None else None
        if org is not None:
            try:
                return await _verified_consumer_org(session, request, user, org)
            except GPUStackHTTPException as exc:
                raise ForbiddenException(
                    message="Invalid or unauthorized organization context",
                    is_openai_exception=True,
                ) from exc
        return user.id if user is not None and user.kind == PrincipalType.USER else None

    async def enforce_resource_request(
        self,
        session,
        request,
        *,
        model_name: Optional[str] = None,
        owner_principal_id=_UNSET,
        resource_category: str = "llm_token",
        user=_UNSET,
        actor_user_id=_UNSET,
        api_key=_UNSET,
        exact: bool = True,
    ) -> Optional[Decimal]:
        """校验消费请求是否超出生效硬预算；超限则每次新建 ForbiddenException 拦截。"""
        state = getattr(request, "state", None)
        if user is _UNSET:
            user = getattr(state, "user", None)
        if api_key is _UNSET:
            api_key = getattr(state, "api_key", None)
        if owner_principal_id is _UNSET:
            owner_principal_id = await self.resolve_consumer_scope(
                session, request, user, api_key
            )
        effective_user_id = (
            getattr(user, "id", None) if actor_user_id is _UNSET else actor_user_id
        )
        api_key_org = (
            getattr(api_key, "owner_principal_id", None) or getattr(user, "id", None)
            if api_key is not None
            else None
        )
        identity = (
            effective_user_id,
            getattr(api_key, "id", None),
            owner_principal_id,
        )
        ratios = await self._ratios_for(
            session, identity, model_name, resource_category, exact, api_key_org
        )
        ratio = max(ratios, default=None)
        if ratio is not None and ratio >= 100:
            raise ForbiddenException(
                message="Billing budget exceeded", is_openai_exception=True
            )
        return ratio

    async def authorize_direct_inference(self, session, request, model_name, user):
        """放行直连推理后将已验证组织归属交给计量链路。"""
        api_key = getattr(request.state, "api_key", None)
        org = await self.resolve_consumer_scope(session, request, user, api_key)
        await self.enforce_resource_request(
            session,
            request,
            model_name=model_name,
            user=user,
            api_key=api_key,
            owner_principal_id=org,
        )
        if api_key is None:
            request.state.billing_consumer_org = org

    async def _resolve_marker_org(
        self, session, request, user, api_key, owner_principal_id
    ) -> Optional[int]:
        """还原并复核缓存标记对应的消费组织归属，用户被移出组织后拒绝放行。"""
        if api_key is not None:
            return api_key.owner_principal_id or user.id
        raw_org = (
            request.headers.get("x-organization-id") if request is not None else None
        )
        if raw_org is not None:
            parsed = parse_strict_org_id(raw_org)
            if parsed is None or parsed != owner_principal_id:
                raise ForbiddenException(
                    message="Invalid billing marker organization",
                    is_openai_exception=True,
                )
        if owner_principal_id is None or owner_principal_id == user.id:
            return user.id
        probe = SimpleNamespace(
            state=SimpleNamespace(), headers=getattr(request, "headers", {})
        )
        try:
            return await _verified_consumer_org(
                session, probe, user, str(owner_principal_id)
            )
        except GPUStackHTTPException as exc:
            raise ForbiddenException(
                message="Organization membership is no longer valid",
                is_openai_exception=True,
            ) from exc

    async def enforce_for_gateway_marker(
        self,
        session,
        request,
        consumer: str,
        model_name: str,
        *,
        owner_principal_id: Optional[int] = None,
    ) -> Optional[Decimal]:
        """从网关缓存标记还原消费主体并校验用户类型、组织成员资格、软删除及硬预算。"""
        if consumer == "none":
            await self.resolve_consumer_scope(session, request, None, None)
            return await self.enforce_resource_request(
                session, request, model_name=model_name, user=None, api_key=None
            )
        prefix, separator, raw_user_id = consumer.rpartition("gpustack-")
        if (
            not separator
            or not raw_user_id.isdecimal()
            or (prefix and not prefix.endswith("."))
        ):
            raise ForbiddenException(
                message="Invalid billing marker identity", is_openai_exception=True
            )
        user = await session.get(Principal, int(raw_user_id))
        api_key = None
        if prefix:
            stmt = select(ApiKey).where(
                ApiKey.access_key == prefix[:-1], ApiKey.user_id == int(raw_user_id)
            )
            api_key = (await session.exec(stmt)).first()
        if (
            user is None
            or user.deleted_at is not None
            or not user.is_active
            or user.kind != PrincipalType.USER
            or (prefix and api_key is None)
            or (
                api_key is not None
                and (
                    api_key.deleted_at is not None
                    or (
                        api_key.expires_at is not None
                        and api_key.expires_at <= utc_now()
                    )
                )
            )
        ):
            raise ForbiddenException(
                message="Invalid billing marker identity", is_openai_exception=True
            )
        resolved_org = await self._resolve_marker_org(
            session, request, user, api_key, owner_principal_id
        )
        ratio = await self.enforce_resource_request(
            session,
            request,
            model_name=model_name,
            user=user,
            api_key=api_key,
            owner_principal_id=resolved_org,
        )
        if api_key is None:
            await persist_authorized_org_grant(
                session,
                user.id,
                resolved_org,
                (request.headers.get("x-request-id") if request is not None else None),
            )
        return ratio


guard = BudgetGuard()
