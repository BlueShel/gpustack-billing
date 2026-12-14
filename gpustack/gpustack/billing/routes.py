"""企业级计费 REST API 路由与请求校验模块。"""

import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape
from math import ceil
from typing import Annotated, Literal, Optional
from uuid import uuid4

from fastapi import APIRouter, Body, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from sqlalchemy import and_, delete as sql_delete, func, or_, update as sql_update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack.api.exceptions import ForbiddenException
from gpustack.api.tenant import TenantContext, _resolve_effective_org_role
from gpustack.billing import budgets as limits
from gpustack.billing import engine
from gpustack.billing.schemas import (
    BillingBudget,
    BillingBudgetAlert,
    BillingCostAllocation,
    BillingInvoice,
    BillingInvoiceItem,
    BillingPricingRule,
    BillingProject,
    BillingSettings,
    InvoiceRequest,
    Report,
    utc_now,
)
from gpustack.mixins.active_record import fuzzy_like
from gpustack.routes.model_routes import _model_route_grant_conditions
from gpustack.schemas.api_keys import ApiKey
from gpustack.schemas.model_routes import AccessPolicyEnum, ModelRoute
from gpustack.schemas.model_usage import ModelUsage, OperationEnum
from gpustack.schemas.principals import Principal, PrincipalType
from gpustack.server.deps import SessionDep, TenantContextDep
from gpustack.utils.rollup_tz import resolve_rollup_tz, rollup_offset_minutes

router = APIRouter()
ALLOCATION_LOCK = asyncio.Lock()
MONEY_QUANTUM = Decimal("0.00000001")
DISPLAY_QUANTUM = Decimal("0.000001")
OPERATIONS = {operation.value for operation in OperationEnum} - {"audit_transcription"}
OPERATIONS.add("audio_transcription")
PROJECT_RECORDS = (BillingProject, BillingCostAllocation, BillingBudget)
TRANSITIONS = {"draft": {"issued", "void"}, "issued": {"paid", "void"}}
BUDGET_TARGET_FIELDS = ("scope_type", "scope_id", "owner_principal_id", "period_type")


def reject_system_principal(tenant: TenantContextDep) -> None:
    """拒绝 SYSTEM 主体访问计费管理接口。"""
    if tenant.user.kind == PrincipalType.SYSTEM:
        raise ForbiddenException(message="System principals cannot access billing APIs")


def money(value: Decimal) -> Decimal:
    """将金额统一四舍五入到八位小数以匹配数据库存储精度。"""
    return value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def numeric(value):
    """为响应对象补充高精度字符串字段并将数值收敛到展示精度。"""
    if isinstance(value, Decimal):
        return float(value.quantize(DISPLAY_QUANTUM, rounding=ROUND_HALF_UP))
    if isinstance(value, dict):
        result = {key: numeric(item) for key, item in value.items()}
        result.update(
            {
                f"{key}_str": format(money(item), "f")
                for key, item in value.items()
                if isinstance(item, Decimal)
            }
        )
        return result
    if isinstance(value, list):
        return [numeric(item) for item in value]
    return value


def require(condition: bool) -> None:
    """不满足权限条件时抛出禁止访问异常。"""
    if not condition:
        raise ForbiddenException(message="Insufficient billing permissions")


def valid(condition: bool, message: str = "Invalid billing configuration") -> None:
    """校验业务输入条件，不满足时返回 422 参数错误。"""
    if not condition:
        raise HTTPException(422, message)


def global_manager(ctx: TenantContext) -> bool:
    """判断当前上下文是否为未切入特定组织的平台管理员。"""
    return engine.platform_admin(ctx) and ctx.current_principal_id is None


def manager(ctx: TenantContext) -> bool:
    """判断当前上下文是否具备组织所有者或管理视图管理员权限。"""
    return engine.owner(ctx) or (
        engine.platform_admin(ctx) and not ctx.current_is_personal_scope
    )


def page_result(items, page, size):
    """按页码和每页条数切分列表并构造标准分页响应结构。"""
    return dict(
        items=items[(page - 1) * size : page * size],
        pagination=dict(
            page=page, perPage=size, total=len(items), totalPage=ceil(len(items) / size)
        ),
    )


def personal_record(ctx, obj) -> bool:
    """判断预算或账单记录是否属于当前用户的个人作用域。"""
    return (
        obj.scope_type == "user"
        and obj.scope_id == ctx.user.id
        and obj.owner_principal_id == ctx.current_principal_id
    )


def pricing_rule_visibility(ctx: TenantContext):
    """构造非全局管理员对定价规则的可见性谓词，并按 model_route_id 精确隔离同名路由。"""
    route_conds = (
        _model_route_grant_conditions(ctx)
        if ctx.current_principal_id is not None
        else [
            col(ModelRoute.access_policy).in_(
                (AccessPolicyEnum.PUBLIC, AccessPolicyEnum.AUTHED)
            )
        ]
    )
    route_match = or_(
        and_(
            BillingPricingRule.model_route_id.is_not(None),
            ModelRoute.id == BillingPricingRule.model_route_id,
        ),
        and_(
            BillingPricingRule.model_route_id.is_(None),
            ModelRoute.name == BillingPricingRule.match_key,
        ),
    )
    visible_route = (
        select(ModelRoute.id)
        .where(ModelRoute.deleted_at.is_(None), route_match, *route_conds)
        .exists()
    )
    hidden_same_name = (
        select(ModelRoute.id)
        .where(
            ModelRoute.deleted_at.is_(None),
            ModelRoute.name == BillingPricingRule.match_key,
            ~func.coalesce(and_(*route_conds), False),
        )
        .exists()
    )
    return or_(
        BillingPricingRule.resource_category != "llm_token",
        and_(
            BillingPricingRule.match_key == "*",
            BillingPricingRule.model_route_id.is_(None),
        ),
        and_(
            visible_route,
            or_(BillingPricingRule.model_route_id.is_not(None), ~hidden_same_name),
        ),
    )


def visible(ctx: TenantContext, obj) -> bool:
    """校验当前租户上下文是否有权读取目标计费记录。"""
    if isinstance(obj, BillingPricingRule) or global_manager(ctx):
        return True
    if manager(ctx):
        return obj.owner_principal_id == ctx.current_principal_id
    return isinstance(obj, (BillingBudget, BillingInvoice)) and personal_record(
        ctx, obj
    )


async def get(session, cls, id, ctx, lock=False):
    """按主键查询计费记录并在必要时加行锁与执行可见性校验。"""
    stmt = select(cls).where(cls.id == id)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    obj = (await session.exec(stmt)).first()
    if obj is None:
        raise HTTPException(404, "Billing record not found")
    require(visible(ctx, obj))
    if cls is BillingPricingRule and not global_manager(ctx):
        allowed = (
            await session.exec(
                select(BillingPricingRule.id).where(
                    BillingPricingRule.id == id, pricing_rule_visibility(ctx)
                )
            )
        ).first()
        require(allowed is not None)
    return obj


def visibility_query(cls, ctx, stmt):
    """按当前租户上下文为查询语句附加可见性过滤条件。"""
    if global_manager(ctx):
        return stmt
    if cls is BillingPricingRule:
        return stmt.where(pricing_rule_visibility(ctx))
    if manager(ctx):
        return stmt.where(cls.owner_principal_id == ctx.current_principal_id)
    if cls not in (BillingBudget, BillingInvoice):
        return stmt.where(False)
    return stmt.where(
        cls.owner_principal_id == ctx.current_principal_id,
        cls.scope_type == "user",
        cls.scope_id == ctx.user.id,
    )


async def visible_rows(session, cls, ctx):
    """查询当前租户上下文下所有可见的计费模型记录。"""
    stmt = visibility_query(cls, ctx, select(cls).order_by(cls.id.desc()))
    return (await session.exec(stmt)).all()


def capabilities(ctx: TenantContext) -> dict:
    """生成前端用于控制菜单和按钮可见性的权限能力字典。"""
    return dict(
        is_platform_admin=engine.platform_admin(ctx),
        is_org_owner=engine.owner(ctx),
        current_principal_id=ctx.current_principal_id,
        current_is_personal_scope=ctx.current_is_personal_scope,
        can_view_all=manager(ctx),
        can_manage_pricing=engine.platform_admin(ctx),
        can_manage_settings=engine.platform_admin(ctx),
        can_manage_projects=manager(ctx),
        can_manage_budgets=manager(ctx),
        can_generate_invoices=manager(ctx),
    )


@router.get("/settings")
async def get_settings(session: SessionDep, ctx: TenantContextDep):
    """获取全局计费配置、汇总时区信息及当前用户的操作权限能力。"""
    obj = await engine.settings(session)
    tz = resolve_rollup_tz()
    return numeric(
        dict(
            **obj.model_dump(),
            rollup_timezone=getattr(tz, "key", str(tz)),
            rollup_utc_offset_minutes=rollup_offset_minutes(),
            capabilities=capabilities(ctx),
        )
    )


def validate_decimal(value: Decimal, precision: int, scale: int) -> None:
    """校验高精度十进制金额的非负性、数值上限与小数位数。"""
    valid(
        value.is_finite() and value >= 0, "Billing monetary values must be nonnegative"
    )
    valid(value < 10 ** (precision - scale), "Billing monetary value is too large")
    try:
        valid(
            value == value.quantize(Decimal(1).scaleb(-scale)),
            "Billing monetary value has too many decimal places",
        )
    except InvalidOperation as exc:
        raise HTTPException(422, "Invalid billing monetary value") from exc


def validated(cls, data, existing=None):
    """校验并构造待持久化的计费配置或业务规则模型实例。"""
    valid(
        set(data)
        <= set(cls.model_fields) - {"id", "created_at", "updated_at", "target_version"}
    )
    try:
        obj = cls.model_validate(
            {**(existing.model_dump() if existing is not None else {}), **data}
        )
    except ValidationError as exc:
        raise HTTPException(422, "Invalid billing configuration fields") from exc
    valid(getattr(obj, "currency", "CNY") in ("CNY", "USD"), "Invalid billing currency")
    for key, value in obj.model_dump().items():
        if isinstance(value, Decimal):
            column_type = cls.__table__.c[key].type
            validate_decimal(value, column_type.precision, column_type.scale)
    return obj


async def commit(session, obj=None):
    """提交会话事务并在唯一约束冲突时回滚抛出 409，成功后失效预算缓存。"""
    if obj is not None:
        session.add(obj)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(409, "Conflicting billing record") from exc
    limits.guard.invalidate()


async def locked_settings(session):
    """加锁读取全局计费配置单行以串行化配置及关联写入操作。"""
    stmt = (
        select(BillingSettings)
        .where(BillingSettings.id == 1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    cfg = (await session.exec(stmt)).first()
    if cfg is None:
        raise HTTPException(503, "Billing settings are unavailable")
    return cfg


@router.put("/settings")
async def put_settings(data: dict, session: SessionDep, ctx: TenantContextDep):
    """更新全局计费配置（仅平台管理员可写，token_unit_size 只读）。"""
    require(engine.platform_admin(ctx))
    valid("token_unit_size" not in data, "Token unit size is read-only")
    valid(
        not {
            "gateway_sync_required_gen",
            "gateway_sync_applied_gen",
            "gateway_activation_gate_gen",
            "config_version",
        }.intersection(data),
        "Gateway sync generations are read-only",
    )
    obj = await locked_settings(session)
    new = validated(BillingSettings, data, obj)
    valid(new.usd_to_cny_rate > 0 and new.invoice_tax_rate <= 1)
    obj.sqlmodel_update({key: getattr(new, key) for key in data})
    obj.currency_symbol = "¥" if obj.currency == "CNY" else "$"
    obj.config_version += 1
    await commit(session, obj)
    return await get_settings(session, ctx)


async def principal_target(session, id: int, kind: PrincipalType) -> Principal:
    """校验指定类型的目标主体存在、未删除且处于启用状态。"""
    target = (
        await session.exec(
            select(Principal).where(
                Principal.id == id,
                Principal.kind == kind,
                Principal.deleted_at.is_(None),
                Principal.is_active,
            )
        )
    ).first()
    require(target is not None)
    return target


async def user_target(session, id: int, org: Optional[int]) -> Principal:
    """校验用户存在且在组织作用域内具备有效成员身份。"""
    user = await principal_target(session, id, PrincipalType.USER)
    if org is not None:
        require(await _resolve_effective_org_role(session, id, org) is not None)
    return user


async def key_target(session, id: int, org: Optional[int]) -> ApiKey:
    """校验 API Key 存在、未删除且归属指定组织。"""
    key = (
        await session.exec(
            select(ApiKey).where(ApiKey.id == id, ApiKey.deleted_at.is_(None))
        )
    ).first()
    require(key is not None and (org is None or key.owner_principal_id == org))
    return key


def allocation_scope_id(value: str) -> int:
    """解析并校验分摊目标 ID 为正的 32 位整型。"""
    try:
        id = int(value)
    except ValueError as exc:
        raise HTTPException(422, "Allocation target must be a positive ID") from exc
    valid(0 < id <= 2**31 - 1, "Allocation target must be a positive ID")
    return id


def check_pricing_boundary(category: str, value: Optional[datetime]) -> None:
    """校验定价规则生效边界是否严格对齐 Token 日边界或算力/存储整点小时边界。"""
    if engine.is_pricing_boundary_aligned(category, value):
        return
    message = (
        "Token pricing effective bounds must align to local midnight"
        if category == "llm_token"
        else "Metered pricing effective bounds must align to UTC hour"
    )
    raise HTTPException(422, message)


async def check_pricing(session, obj):
    """校验定价规则的类别、操作类型、生效时间区间及关联模型路由。"""
    valid(obj.resource_category in engine.CATEGORIES)
    valid(bool(obj.name.strip() and obj.match_key.strip()))
    valid(obj.operation is None or obj.operation in OPERATIONS)
    check_pricing_boundary(obj.resource_category, obj.effective_from)
    check_pricing_boundary(obj.resource_category, obj.effective_to)
    valid(
        not (obj.effective_from and obj.effective_to)
        or engine.as_utc(obj.effective_from) < engine.as_utc(obj.effective_to),
        "Pricing rule start must precede its end",
    )
    if obj.model_route_id is not None:
        route = await session.get(ModelRoute, obj.model_route_id)
        valid(
            route is not None and route.deleted_at is None, "Model route was not found"
        )


async def check_project(session, obj):
    """校验计费项目状态、名称编码以及负责人组织成员身份。"""
    valid(obj.status in ("active", "archived"))
    valid(bool(obj.code.strip() and obj.name.strip()))
    if obj.owner_principal_id is not None:
        await principal_target(session, obj.owner_principal_id, PrincipalType.ORG)
    if obj.lead_user_id is not None:
        user = await user_target(session, obj.lead_user_id, obj.owner_principal_id)
        obj.lead_user_name = user.display_name or user.name


async def budget_owner(session, ctx, obj):
    """解析并校验预算目标主体与归属组织，平台预算禁止指定组织。"""
    scope, target = obj.scope_type, obj.scope_id
    owner = obj.owner_principal_id
    if scope == "platform":
        require(global_manager(ctx) and owner is None)
        valid(target is None, "A platform budget cannot have a target ID")
        return None
    valid(scope in ("organization", "user", "project", "api_key"))
    valid(target is not None and target > 0, "A budget requires a positive target ID")
    if scope == "organization":
        require(owner is None or owner == target)
        owner = target
    elif scope == "project":
        project = await get(session, BillingProject, target, ctx, True)
        require(owner is None or owner == project.owner_principal_id)
        owner = project.owner_principal_id
    elif scope == "api_key":
        key = await key_target(session, target, owner)
        owner = key.owner_principal_id
    if owner is None:
        valid(False, "An organization is required for this budget target")
    await principal_target(session, owner, PrincipalType.ORG)
    if scope == "user":
        await user_target(session, target, owner)
    return owner


async def check_budget(session, ctx, obj):
    """校验预算周期、限额、告警阈值及 Webhook 地址安全性。"""
    valid(
        obj.period_type in ("monthly", "daily", "weekly", "total")
        and obj.limit_amount > 0
    )
    valid(
        all(1 <= t <= 1000 for t in obj.alert_thresholds),
        "Budget thresholds must be between 1 and 1000",
    )
    obj.owner_principal_id = await budget_owner(session, ctx, obj)
    if obj.webhook_url:
        await limits.validate_webhook(obj.webhook_url)


async def _bind_allocation_route(session, ctx, obj, existing):
    """将租户可见的唯一活跃路由绑定到分摊规则。"""
    route_id = obj.model_route_id
    if (
        existing is not None
        and existing.model_route_id is not None
        and existing.scope_value == obj.scope_value
    ):
        route_id = existing.model_route_id
    query = engine.allocation_route_query(obj.scope_value, route_id)
    if not global_manager(ctx):
        query = query.where(*_model_route_grant_conditions(ctx))
    matches = (await session.exec(query.limit(2))).all()
    valid(len(matches) == 1, "Allocation model route is missing or ambiguous")
    obj.model_route_id = matches[0]


async def _check_allocation_target(session, ctx, obj, existing):
    """核对作用域目标，并清除不适用的路由绑定。"""
    scope, value = obj.scope_type, obj.scope_value
    if scope == "model_route":
        valid(bool(value.strip()))
        await _bind_allocation_route(session, ctx, obj, existing)
        return
    obj.model_route_id = None
    if scope == "resource_type":
        valid(value in engine.CATEGORIES)
        return
    valid(scope in ("organization", "user", "api_key"))
    target = allocation_scope_id(value)
    obj.scope_value = str(target)
    if scope == "organization":
        require(obj.owner_principal_id in (None, target))
        await principal_target(session, target, PrincipalType.ORG)
    elif scope == "user":
        await user_target(session, target, obj.owner_principal_id)
    else:
        await key_target(session, target, obj.owner_principal_id)


async def check_allocation(session, ctx, obj, *, existing=None, explicit_owner=False):
    """校验分摊规则目标并在行锁下确保同范围启用比例之和不超过 100%。"""
    valid(0 < obj.allocation_percent <= 100)
    project = await get(session, BillingProject, obj.project_id, ctx, True)
    if explicit_owner:
        require(obj.owner_principal_id == project.owner_principal_id)
    obj.owner_principal_id = project.owner_principal_id
    await _check_allocation_target(session, ctx, obj, existing)
    if not obj.enabled:
        return
    same_target = (
        BillingCostAllocation.model_route_id == obj.model_route_id
        if obj.scope_type == "model_route"
        else BillingCostAllocation.scope_value == obj.scope_value
    )
    rules = (
        await session.exec(
            select(BillingCostAllocation)
            .where(
                BillingCostAllocation.owner_principal_id == obj.owner_principal_id,
                BillingCostAllocation.scope_type == obj.scope_type,
                same_target,
                BillingCostAllocation.enabled,
            )
            .with_for_update()
        )
    ).all()
    total = sum(rule.allocation_percent for rule in rules if rule.id != obj.id)
    valid(total + obj.allocation_percent <= 100, "Allocation percentage exceeds 100%")


async def check_save(session, ctx, obj, *, existing=None, explicit_owner=False):
    """按记录类型分派业务校验并校验归属组织权限。"""
    if isinstance(obj, BillingPricingRule):
        await check_pricing(session, obj)
        return
    if isinstance(obj, BillingProject):
        await check_project(session, obj)
    elif isinstance(obj, BillingCostAllocation):
        await check_allocation(
            session, ctx, obj, existing=existing, explicit_owner=explicit_owner
        )
    elif isinstance(obj, BillingBudget):
        await check_budget(session, ctx, obj)
    require(global_manager(ctx) or obj.owner_principal_id == ctx.current_principal_id)


def hard_budget_scope(obj):
    """提取启用硬拦截的预算作用域元组用于触发网关认证同步。"""
    if isinstance(obj, BillingBudget) and obj.enabled and obj.hard_limit_enabled:
        return obj.scope_type, obj.scope_id, obj.owner_principal_id
    return None


def require_writer(ctx, cls):
    """校验当前用户是否具备写入目标计费实体类型的权限。"""
    require(engine.platform_admin(ctx) if cls is BillingPricingRule else manager(ctx))


@asynccontextmanager
async def mutation_lock(session, cls):
    """对项目、分摊与预算写入加进程锁和数据库行锁以串行化并发校验。"""
    if cls in PROJECT_RECORDS:
        # 统一锁序保证分摊写入与项目删除串行完成。
        async with ALLOCATION_LOCK:
            cfg = await locked_settings(session)
            try:
                yield cfg
            except BaseException:
                await session.rollback()
                raise
    else:
        yield await locked_settings(session)


def _apply_entity_update(existing, new) -> None:
    """将校验后的更新字段写回已锁定实体，并在预算目标变更时递增版本号。"""
    target_changed = isinstance(existing, BillingBudget) and any(
        getattr(new, field) != getattr(existing, field)
        for field in BUDGET_TARGET_FIELDS
    )
    next_version = (
        (existing.target_version or 1) + 1
        if target_changed
        else getattr(existing, "target_version", None)
    )
    existing.sqlmodel_update(
        new.model_dump(exclude={"id", "created_at", "updated_at", "target_version"})
    )
    if isinstance(existing, BillingBudget):
        existing.target_version = next_version


def _prepare_save_data(ctx, cls, data, existing):
    """为直接归属组织的记录填充默认值并校验租户范围。"""
    if cls in (BillingPricingRule, BillingCostAllocation):
        return data
    if not global_manager(ctx):
        require(
            data.get("owner_principal_id", ctx.current_principal_id)
            == ctx.current_principal_id
        )
    return (
        {"owner_principal_id": ctx.current_principal_id, **data}
        if existing is None
        else data
    )


def _gateway_sync_generation(cls, cfg, changed):
    """在预算写入事务中推进所需代际，并返回仍待网关确认的代际。"""
    if cls is not BillingBudget:
        return None
    if changed:
        cfg.gateway_sync_required_gen += 1
    if cfg.gateway_sync_applied_gen < cfg.gateway_sync_required_gen:
        return cfg.gateway_sync_required_gen
    return None


async def _validate_save(cls, data, session, ctx, record_id):
    """在写锁下重新读取记录并验证本次修改。"""
    existing = (
        await get(session, cls, record_id, ctx, True) if record_id is not None else None
    )
    data = _prepare_save_data(ctx, cls, data, existing)
    if (
        cls is BillingCostAllocation
        and existing is not None
        and data.get("scope_value", existing.scope_value) != existing.scope_value
        and "model_route_id" not in data
    ):
        data = {**data, "model_route_id": None}
    new = validated(cls, data, existing)
    await check_save(
        session,
        ctx,
        new,
        existing=existing,
        explicit_owner="owner_principal_id" in data,
    )
    if existing is not None and cls is not BillingPricingRule:
        require(new.owner_principal_id == existing.owner_principal_id)
    return existing, new


async def _save_phase(cls, data, session, ctx, record_id, gate):
    """按需先提交网关门禁，确认后再提交已启用的预算。"""
    from gpustack.server.gateway_auth_reconciler import billing_gateway_enabled

    async with mutation_lock(session, cls) as cfg:
        existing, new = await _validate_save(cls, data, session, ctx, record_id)
        new_scope = hard_budget_scope(new)
        changed = hard_budget_scope(existing) != new_scope
        if gate is not None:
            if (
                cfg.gateway_activation_gate_gen != gate
                or cfg.gateway_sync_applied_gen < gate
            ):
                raise HTTPException(
                    503, "Billing gateway activation changed; please retry"
                )
            cfg.gateway_activation_gate_gen = 0
        elif changed and new_scope is not None and billing_gateway_enabled():
            cfg.gateway_sync_required_gen += 1
            cfg.gateway_activation_gate_gen = cfg.gateway_sync_required_gen
            pending = cfg.gateway_activation_gate_gen
            await session.commit()
            return None, pending
        obj = existing or new
        if existing is not None:
            _apply_entity_update(existing, new)
        generation = _gateway_sync_generation(cls, cfg, changed or gate is not None)
        cfg.config_version += 1
        await commit(session, obj)
        return numeric(obj.model_dump()), generation


async def save(cls, data, session, ctx, id=None):
    """先确认必要的网关门禁，再提交配置并确认精确网关策略。"""
    require_writer(ctx, cls)
    result, generation = await _save_phase(cls, data, session, ctx, id, None)
    if result is None:
        await request_gateway_auth_sync(session, generation)
        result, generation = await _save_phase(cls, data, session, ctx, id, generation)
    if generation is not None:
        await request_gateway_auth_sync(session, generation)
    return result


async def request_gateway_auth_sync(session, required_gen):
    """等待网关确认数据库代际，失败时向管理调用方返回 503。"""
    from gpustack.server.gateway_auth_reconciler import sync_gateway_auth_now

    try:
        await sync_gateway_auth_now(session, required_gen)
    except Exception as exc:
        raise HTTPException(
            503, "Failed to synchronize hard budget policy to gateway"
        ) from exc


async def check_project_references(session, id):
    """删除项目前加锁检查是否存在关联的分摊规则或项目预算。"""
    for cls, condition in (
        (BillingCostAllocation, BillingCostAllocation.project_id == id),
        (
            BillingBudget,
            (BillingBudget.scope_type == "project") & (BillingBudget.scope_id == id),
        ),
    ):
        linked = (
            await session.exec(
                select(cls.id).where(condition).limit(1).with_for_update()
            )
        ).first()
        valid(linked is None, "Project is linked to a billing rule")


def _search_condition(cls, search: str):
    """构造按表字段下推的 SQL 模糊搜索条件，项目实体额外支持数字 ID 精确匹配。"""
    term = search.strip()
    if not term:
        return None
    if cls is BillingProject:
        conds = [
            fuzzy_like(BillingProject.name, term),
            fuzzy_like(BillingProject.code, term),
            fuzzy_like(BillingProject.cost_center, term),
        ]
        if term.isdecimal() and 0 < int(term) <= 2**31 - 1:
            conds.append(BillingProject.id == int(term))
        return or_(*conds)
    if cls is BillingPricingRule:
        return or_(
            fuzzy_like(BillingPricingRule.name, term),
            fuzzy_like(BillingPricingRule.match_key, term),
        )
    return fuzzy_like(cls.name, term)


def _apply_listing_filters(
    cls,
    stmt,
    *,
    resource_category: Optional[str],
    enabled: Optional[bool],
    require_org_owner: Optional[bool],
    search: Optional[str],
):
    """将资源类别、启用状态、组织归属要求与搜索关键词下推到 SQL 查询。"""
    if resource_category:
        col_cat = getattr(cls, "resource_category", None)
        stmt = stmt.where(
            col_cat == resource_category if col_cat is not None else False
        )
    if enabled is not None:
        col_enabled = getattr(cls, "enabled", None)
        stmt = stmt.where(col_enabled == enabled if col_enabled is not None else False)
    if require_org_owner is True and hasattr(cls, "owner_principal_id"):
        stmt = stmt.where(cls.owner_principal_id.is_not(None))
    if search:
        cond = _search_condition(cls, search)
        if cond is not None:
            stmt = stmt.where(cond)
    return stmt


def register(path, cls):
    """为定价、项目、分摊和预算实体批量注册 CRUD 路由。"""

    async def listing(
        session: SessionDep,
        ctx: TenantContextDep,
        page: Annotated[int, Query(ge=1)] = 1,
        perPage: Annotated[int, Query(ge=1, le=1000)] = 50,
        resource_category: Optional[str] = None,
        enabled: Optional[bool] = None,
        require_org_owner: Optional[bool] = None,
        search: Optional[str] = None,
    ):
        """通过 SQL 条件过滤、总行数统计与分页偏移查询当前上下文可见列表。"""
        base = visibility_query(cls, ctx, select(cls))
        base = _apply_listing_filters(
            cls,
            base,
            resource_category=resource_category,
            enabled=enabled,
            require_org_owner=require_org_owner,
            search=search,
        )
        total = int(
            (
                await session.exec(select(func.count()).select_from(base.subquery()))
            ).one()
        )
        rows = (
            await session.exec(
                base.order_by(cls.id.desc()).offset((page - 1) * perPage).limit(perPage)
            )
        ).all()
        items = [await list_item(session, ctx, obj) for obj in rows]
        result = dict(
            items=items,
            pagination=dict(
                page=page,
                perPage=perPage,
                total=total,
                totalPage=ceil(total / perPage),
            ),
        )
        return numeric(result)

    async def create(data: dict, session: SessionDep, ctx: TenantContextDep):
        """创建新的计费配置记录。"""
        return await save(cls, data, session, ctx)

    async def update(id: int, data: dict, session: SessionDep, ctx: TenantContextDep):
        """更新指定主键的计费配置记录。"""
        return await save(cls, data, session, ctx, id)

    async def delete(id: int, session: SessionDep, ctx: TenantContextDep):
        """删除指定主键的计费配置记录并按需触发网关同步。"""
        require_writer(ctx, cls)
        async with mutation_lock(session, cls) as cfg:
            obj = await get(session, cls, id, ctx, True)
            if cls is BillingProject:
                await check_project_references(session, id)
            generation = _gateway_sync_generation(
                cls, cfg, hard_budget_scope(obj) is not None
            )
            await session.delete(obj)
            cfg.config_version += 1
            await commit(session)
        if generation is not None:
            await request_gateway_auth_sync(session, generation)
        return {}

    for method, suffix, fn in [
        ("GET", "", listing),
        ("POST", "", create),
        ("PUT", "/{id}", update),
        ("DELETE", "/{id}", delete),
    ]:
        router.add_api_route(
            path + suffix, fn, methods=[method], name=fn.__name__ + "_" + cls.__name__
        )


async def list_item(session, ctx, obj):
    """序列化列表项，为预算附加实时状态并向非管理员脱敏 Webhook 地址。"""
    data = obj.model_dump()
    if isinstance(obj, BillingBudget):
        data.update(await limits.budget_status(session, obj))
        if not manager(ctx):
            data.pop("webhook_url")
    return data


for path, model in [
    ("/pricing-rules", BillingPricingRule),
    ("/projects", BillingProject),
    ("/allocations", BillingCostAllocation),
    ("/budgets", BillingBudget),
]:
    register(path, model)


async def _sync_model_candidates(session, include_private: bool):
    """收集可同步的模型路由（同名路由按 route_id 逐条绑定）与历史用量名称。"""
    stmt = (
        select(ModelRoute)
        .where(ModelRoute.deleted_at.is_(None))
        .order_by(ModelRoute.name, ModelRoute.id)
    )
    routes = (await session.exec(stmt)).all()
    name_counts = Counter(route.name for route in routes)
    candidates = [
        (route.name, route.id)
        for route in routes
        if include_private
        or route.access_policy in (AccessPolicyEnum.PUBLIC, AccessPolicyEnum.AUTHED)
    ]
    if not include_private:
        return candidates, name_counts
    seen_names = set(name_counts)
    history = (
        await session.exec(
            select(ModelUsage.model_route_name, ModelUsage.model_name).distinct()
        )
    ).all()
    for route_name, model_name in history:
        name = route_name or model_name
        if name and name not in seen_names:
            seen_names.add(name)
            candidates.append((name, None))
    return candidates, name_counts


def _synced_rule_name(name: str, route_id: Optional[int], name_counts: Counter) -> str:
    """为同名多路由同步生成可区分且不超长的定价规则名称。"""
    if route_id is None or name_counts[name] <= 1:
        return name
    suffix = f" (#{route_id})"
    return f"{name[: 128 - len(suffix)]}{suffix}"


def _should_skip_sync_candidate(
    name: str,
    route_id: Optional[int],
    name_counts: Counter,
    existing_routes: set,
    existing_bare_keys: set,
    existing_all_keys: set,
) -> bool:
    """判断待同步候选路由或历史模型名称是否已存在对应定价规则。"""
    if route_id is not None:
        return route_id in existing_routes or (
            name_counts[name] == 1 and name in existing_bare_keys
        )
    return name in existing_all_keys


@router.post("/pricing-rules/sync-models")
async def sync_models(
    session: SessionDep,
    ctx: TenantContextDep,
    data: Annotated[Optional[dict], Body()] = None,
):
    """从公开及已认证模型路由与历史用量同步缺失的 Token 定价规则。"""
    require(engine.platform_admin(ctx))
    cfg = await locked_settings(session)
    include_private = bool((data or {}).get("include_private", False))
    candidates, name_counts = await _sync_model_candidates(session, include_private)
    existing_rules = (
        await session.exec(
            select(BillingPricingRule).where(
                BillingPricingRule.resource_category == "llm_token"
            )
        )
    ).all()
    existing_bare_keys = {
        r.match_key for r in existing_rules if r.model_route_id is None
    }
    existing_all_keys = {r.match_key for r in existing_rules}
    existing_routes = {
        r.model_route_id for r in existing_rules if r.model_route_id is not None
    }
    items = []
    for name, route_id in candidates:
        if _should_skip_sync_candidate(
            name,
            route_id,
            name_counts,
            existing_routes,
            existing_bare_keys,
            existing_all_keys,
        ):
            continue
        prices = {}
        for key in [
            "input_price_per_1m",
            "cached_input_price_per_1m",
            "output_price_per_1m",
            "per_request_price",
        ]:
            k = "default_" + key
            value = (data or {}).get(k)
            prices[key] = getattr(cfg, k, 0) if value is None else value
        obj = validated(
            BillingPricingRule,
            dict(
                name=_synced_rule_name(name, route_id, name_counts),
                match_key=name,
                model_route_id=route_id,
                resource_category="llm_token",
                currency=cfg.currency,
                **prices,
            ),
        )
        session.add(obj)
        items.append(obj)
        if route_id is not None:
            existing_routes.add(route_id)
        existing_all_keys.add(name)
    cfg.config_version += 1
    await commit(session)
    return numeric(
        dict(
            created=len(items),
            skipped=len(candidates) - len(items),
            items=[i.model_dump() for i in items],
        )
    )


@router.post("/budgets/evaluate")
async def evaluate(session: SessionDep, ctx: TenantContextDep):
    """手动评估当前上下文可见预算并触发去重告警。"""
    require(manager(ctx))
    return numeric(
        await limits.evaluate(session, await visible_rows(session, BillingBudget, ctx))
    )


async def visible_alerts(session, ctx, status=None, budget_id=None):
    """按角色与不可变告警快照字段查询可见的预算告警记录。"""
    stmt = select(BillingBudgetAlert).order_by(BillingBudgetAlert.id.desc())
    if not global_manager(ctx):
        stmt = stmt.where(
            BillingBudgetAlert.owner_principal_id == ctx.current_principal_id
        )
    if not manager(ctx):
        # 直接按告警落库时的不可变作用域快照过滤，避免预算改绑后泄露历史告警。
        stmt = stmt.where(
            BillingBudgetAlert.owner_principal_id.is_not(None),
            BillingBudgetAlert.scope_type == "user",
            BillingBudgetAlert.scope_id == ctx.user.id,
        )
    if status is not None:
        stmt = stmt.where(BillingBudgetAlert.status == status)
    if budget_id is not None:
        stmt = stmt.where(BillingBudgetAlert.budget_id == budget_id)
    return (await session.exec(stmt)).all()


@router.get("/alerts")
async def alerts(
    session: SessionDep,
    ctx: TenantContextDep,
    status: Optional[str] = None,
    budget_id: Optional[int] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    perPage: Annotated[int, Query(ge=1, le=1000)] = 50,
):
    """分页查询预算告警列表并对非管理员脱敏错误详情。"""
    rows = await visible_alerts(session, ctx, status, budget_id)
    hide = {"webhook_error"} if not manager(ctx) else set()
    result = page_result(rows, page, perPage)
    result["items"] = [row.model_dump(exclude=hide) for row in result["items"]]
    return numeric(result)


@router.post("/alerts/{id}/acknowledge")
async def ack(id: int, session: SessionDep, ctx: TenantContextDep):
    """将指定预算告警标记为已确认状态。"""
    require(manager(ctx))
    alert = await get(session, BillingBudgetAlert, id, ctx, True)
    if alert.status == "acknowledged":
        return numeric(alert.model_dump())
    alert.status = "acknowledged"
    alert.acknowledged_at = utc_now()
    alert.acknowledged_by = ctx.user.id
    await commit(session, alert)
    return numeric(alert.model_dump())


def currency(cfg):
    """提取当前全局计费币种及货币符号字段。"""
    return dict(currency=cfg.currency, currency_symbol=cfg.currency_symbol)


async def report_projects(session, ctx):
    """查询当前租户上下文在报表中可见的计费项目映射。"""
    stmt = select(BillingProject)
    if not global_manager(ctx):
        if ctx.current_is_personal_scope or ctx.current_principal_id is None:
            return {}
        stmt = stmt.where(BillingProject.owner_principal_id == ctx.current_principal_id)
    return {project.id: project for project in (await session.exec(stmt)).all()}


def valid_report(q):
    """校验报表请求的时间范围（最长 5 年）与作用域参数合法性。"""
    valid(
        date.min < q.start_date <= q.end_date < date.max, "Invalid billing date range"
    )
    valid(
        (q.end_date - q.start_date).days <= 1830,
        "Billing date range cannot exceed 1830 days",
    )
    valid(q.scope in ("all", "self"), "Invalid billing report scope")


async def report_shares(session, ctx, rows):
    """计算计费事实在可见项目上的分摊比例。"""
    projects = await report_projects(session, ctx)
    shares = await engine.shares(session, rows)
    return [
        (pid if pid in projects else None, fact, percent)
        for pid, fact, percent in shares
    ]


async def report_facts(session, ctx, q, split=False):
    """按租户、筛选条件和项目分摊逻辑加载计费事实明细。"""
    valid_report(q)
    direct_ids, filter_ids = set(q.project_ids), set(q.filters.project_ids)
    ids = (
        direct_ids & filter_ids
        if direct_ids and filter_ids
        else direct_ids or filter_ids
    )
    if direct_ids and filter_ids and not ids:
        return []
    rows = await engine.facts(session, q, ctx)
    if not ids and not split:
        return rows
    result = []
    for pid, fact, percent in await report_shares(session, ctx, rows):
        if ids and pid not in ids:
            continue
        item = dict(fact, project=pid)
        for key in (
            "input_tokens",
            "cached_tokens",
            "output_tokens",
            "request_count",
            "quantity",
            "amount",
        ):
            item[key] = Decimal(item[key]) * percent / 100
        result.append(item)
    return result


def grouped(rows, key):
    """按指定键对计费事实列表进行分组。"""
    groups = defaultdict(list)
    for r in rows:
        groups[r[key]].append(r)
    return groups


def percentage(value, total):
    """计算部分值占总值的百分比，总值为零时返回 0。"""
    return value * 100 / total if total else 0


async def previous_facts(session, ctx, q):
    """查询当前时间窗口紧邻上一周期的计费事实用于环比计算。"""
    span = (q.end_date - q.start_date).days + 1
    last_day = q.end_date.toordinal() - span
    if last_day <= 1:
        return []
    return await report_facts(
        session,
        ctx,
        q.model_copy(
            update=dict(
                start_date=date.fromordinal(max(2, q.start_date.toordinal() - span)),
                end_date=date.fromordinal(last_day),
            )
        ),
    )


async def filter_options(session, ctx, data):
    """汇总当前报表可见范围内的用户、组织、密钥、模型和项目筛选项。"""
    options = {
        plural: [
            dict(id=id, name=group[0][key + "_name"] or str(id))
            for id, group in grouped(data, key).items()
            if id is not None
        ]
        for plural, key in [
            ("users", "user"),
            ("organizations", "organization"),
            ("api_keys", "api_key"),
        ]
    }
    options["models"] = sorted(
        {r["model"] for r in data if r["resource_category"] == "llm_token"}
    )
    projects = await report_projects(session, ctx)
    ids = {r["project"] for r in data if "project" in r}
    if not ids:
        ids = {pid for pid, _, _ in await report_shares(session, ctx, data)}
    options["projects"] = [
        dict(id=id, name=projects[id].name) for id in sorted(ids - {None})
    ]
    return options


@router.post("/summary")
async def summary(q: Report, session: SessionDep, ctx: TenantContextDep):
    """生成总览汇总统计、时间序列、分类占比、模型排行和筛选项。"""
    data = await report_facts(session, ctx, q)
    totals = engine.metrics(data)
    total = totals["total_cost"]
    prev = engine.metrics(await previous_facts(session, ctx, q))["total_cost"]
    series = [
        dict(date=d, **engine.metrics(g))
        for d, g in sorted(grouped(data, "date").items())
    ]
    categories = [
        dict(category=c, cost=totals[k], percent=percentage(totals[k], total))
        for c, k in engine.CATEGORIES.items()
    ]
    models = [
        dict(
            name=m,
            cost=t["total_cost"],
            total_tokens=t["total_tokens"],
            api_requests=t["api_requests"],
        )
        for m, g in grouped(
            [r for r in data if r["resource_category"] == "llm_token"], "model"
        ).items()
        if (t := engine.metrics(g))
    ]
    return numeric(
        dict(
            **currency(await engine.settings(session)),
            **totals,
            previous_total_cost=prev,
            delta_percent=percentage(total - prev, prev),
            series=series,
            category_breakdown=categories,
            top_models=sorted(models, key=lambda x: (-x["cost"], x["name"])),
            filter_options=await filter_options(session, ctx, data),
            active_budgets=sum(
                b.enabled for b in await visible_rows(session, BillingBudget, ctx)
            ),
            triggered_alerts=len(await visible_alerts(session, ctx, "triggered")),
        )
    )


async def breakdown_data(q, session, ctx, *, export=False):
    """按指定分组维度聚合计费明细指标与成本占比。"""
    valid(
        q.group_by
        in ("model", "user", "organization", "api_key", "project", "resource_category")
    )
    data = await report_facts(session, ctx, q, q.group_by == "project")
    totals = engine.metrics(data)
    items = []
    projects = (
        {p.id: p.name for p in (await report_projects(session, ctx)).values()}
        if q.group_by == "project"
        else {}
    )
    for value, group in grouped(data, q.group_by).items():
        f = group[0]
        m = engine.metrics(group)
        name = (
            projects.get(value)
            or f.get(q.group_by + "_name")
            or str(value or "Unallocated")
        )
        items.append(
            dict(
                key=str(value),
                entity_id=(
                    value
                    if isinstance(value, int)
                    else f.get("model_route_id") if q.group_by == "model" else None
                ),
                name=name,
                sub_label=f["resource_category"],
                deleted=False,
                **m,
                cost_share_percent=percentage(m["total_cost"], totals["total_cost"]),
            )
        )
    items.sort(key=lambda item: item["key"])
    if export:
        items.sort(key=lambda item: item["total_cost"], reverse=True)
    else:
        valid(q.order_by in totals or q.order_by in ("name", "cost_share_percent"))
        items.sort(key=lambda item: item[q.order_by], reverse=q.descending)
    return items, totals


@router.post("/breakdown")
async def breakdown(q: Report, session: SessionDep, ctx: TenantContextDep):
    """分页返回按维度聚合的计费明细统计结果。"""
    items, totals = await breakdown_data(q, session, ctx)
    return numeric(
        dict(
            **currency(await engine.settings(session)),
            group_by=q.group_by,
            summary=totals,
            **page_result(items, q.page, q.perPage),
        )
    )


def export_rows(items):
    """将聚合明细列表导出为防注入 CSV 流式响应。"""
    keys = list(items[0]) if items else ["name", "total_cost"]
    return engine.csv_response(keys, ([i[k] for k in keys] for i in items))


@router.post("/breakdown/export")
async def export_breakdown(q: Report, session: SessionDep, ctx: TenantContextDep):
    """导出全量维度计费明细 CSV 文件（忽略分页参数）。"""
    items, _ = await breakdown_data(q, session, ctx, export=True)
    return export_rows(items)


async def chargeback_data(q, session, ctx):
    """按项目汇总成本分摊与未分摊金额。"""
    data = await report_facts(session, ctx, q, True)
    groups = grouped(data, "project")
    total = engine.metrics(data)["total_cost"]
    unallocated = engine.metrics(groups.pop(None, []))["total_cost"]
    projects = await report_projects(session, ctx)
    rules = await visible_rows(session, BillingCostAllocation, ctx)
    rule_counts = defaultdict(int)
    for rule in rules:
        if rule.enabled:
            rule_counts[rule.project_id] += 1
    items = []
    for id, group in groups.items():
        project = projects.get(id)
        if project is None:
            continue
        m = engine.metrics(group)
        items.append(
            dict(
                project_id=id,
                project_name=project.name,
                project_code=project.code,
                cost_center=project.cost_center,
                lead_user_name=project.lead_user_name,
                allocated_cost=m["total_cost"],
                share_percent=percentage(m["total_cost"], total),
                rule_count=rule_counts[id],
                **m,
            )
        )
    items.sort(key=lambda item: (-item["allocated_cost"], item["project_id"]))
    return dict(
        **currency(await engine.settings(session)),
        items=items,
        total_cost=total,
        allocated_cost=total - unallocated,
        unallocated_cost=unallocated,
    )


@router.post("/chargeback")
async def chargeback(q: Report, session: SessionDep, ctx: TenantContextDep):
    """返回团队项目分摊成本汇总报表。"""
    return numeric(await chargeback_data(q, session, ctx))


@router.post("/chargeback/export")
async def export_chargeback(q: Report, session: SessionDep, ctx: TenantContextDep):
    """导出团队项目分摊成本 CSV 文件。"""
    return export_rows((await chargeback_data(q, session, ctx))["items"])


@router.get("/invoices")
async def invoices(
    session: SessionDep,
    ctx: TenantContextDep,
    page: Annotated[int, Query(ge=1)] = 1,
    perPage: Annotated[int, Query(ge=1, le=1000)] = 50,
):
    """分页查询当前上下文可见的账单列表。"""
    return numeric(
        page_result(
            [invoice_dump(r) for r in await visible_rows(session, BillingInvoice, ctx)],
            page,
            perPage,
        )
    )


def invoice_dump(invoice):
    """导出账单展示字段并剔除内部幂等键与参数指纹。"""
    return invoice.model_dump(exclude={"idempotency_key", "idempotency_fingerprint"})


def invoice_key(q, header):
    """合并并校验请求体与请求头中的账单生成幂等键。"""
    body = q.idempotency_key
    valid(
        body is None or header is None or body == header, "Idempotency keys must match"
    )
    key = body or header
    valid(key is None or bool(key.strip()), "Idempotency key cannot be blank")
    return key


def invoice_fingerprint(q: InvoiceRequest, org: Optional[int]) -> str:
    """计算账单生成请求参数的规范 SHA-256 指纹，用于校验同键异参冲突。"""
    tax_rate = None
    if q.tax_rate is not None:
        validate_decimal(q.tax_rate, 10, 6)
        tax_rate = format(q.tax_rate.quantize(MONEY_QUANTUM), "f")
    payload = {
        "owner_principal_id": org,
        "scope_type": q.scope_type,
        "scope_id": q.scope_id,
        "period_start": q.period_start.isoformat(),
        "period_end": q.period_end.isoformat(),
        "tax_rate": tax_rate,
        "notes": q.notes,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _legacy_invoice_matches(
    invoice: BillingInvoice, q: InvoiceRequest, org: Optional[int]
) -> bool:
    """兼容核对遗留无指纹 v1 账单的全部请求参数及显式传入税率。"""
    if q.tax_rate is None:
        return False
    validate_decimal(q.tax_rate, 10, 6)
    return (
        invoice.owner_principal_id == org
        and invoice.scope_type == q.scope_type
        and invoice.scope_id == q.scope_id
        and invoice.period_start == q.period_start
        and invoice.period_end == q.period_end
        and invoice.notes == q.notes
        and invoice.tax_rate == q.tax_rate
    )


async def existing_invoice(session, ctx, q, key, *, lock=False):
    """按幂等键检索已生成账单，校验归属权限、全参数指纹及 v1 遗留账单一致性。"""
    if key is None:
        return None
    stmt = select(BillingInvoice).where(BillingInvoice.idempotency_key == key)
    if lock:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    invoice = (await session.exec(stmt)).first()
    if invoice is None:
        return None
    require(visible(ctx, invoice))
    org = (
        invoice.owner_principal_id
        if q.scope_type == "project"
        else ctx.current_principal_id
    )
    if q.scope_type == "platform":
        org = None
    elif q.scope_type == "organization":
        org = q.scope_id
    fingerprint = invoice_fingerprint(q, org)
    if invoice.idempotency_fingerprint is None:
        matched = _legacy_invoice_matches(invoice, q, org)
    else:
        matched = invoice.idempotency_fingerprint == fingerprint
    if not matched:
        raise HTTPException(
            409,
            "Idempotency key was already used with different invoice parameters",
        )
    return invoice


async def invoice_target(session, ctx, q, *, lock=False):
    """解析账单目标作用域并校验操作人越权范围。"""
    scope, target = q.scope_type, q.scope_id
    org = ctx.current_principal_id
    if scope == "platform":
        require(global_manager(ctx))
        valid(target is None, "A platform invoice cannot have a target ID")
        return None, "Platform"
    require(target is not None)
    if scope == "organization":
        require(global_manager(ctx) or target == org)
        principal = await principal_target(session, target, PrincipalType.ORG)
        return principal.id, principal.display_name or principal.name
    if scope == "project":
        project = await get(session, BillingProject, target, ctx, lock=lock)
        return project.owner_principal_id, project.name
    valid(scope == "user")
    user = await user_target(session, target, org)
    return org, user.display_name or user.name


def scaled_int(value: int, share: Decimal) -> int:
    """按分摊百分比折算账单明细展示整数指标。"""
    if share == 100:
        return value
    return int(
        (Decimal(value) * share / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    )


def scaled_decimal_str(value: int, share: Decimal) -> str:
    """按分摊百分比计算精确小数归属量并格式化为八位小数字符串。"""
    return format(money(Decimal(value) * share / Decimal(100)), "f")


def invoice_item(fact, project_name):
    """将单条计费事实冻结转换为不可变账单明细行，并记录原始量、小数归属量与折算结果。"""
    pricing = fact["pricing"]
    raw_quantity = Decimal(fact["quantity"])
    share = Decimal(fact.get("share_percent", Decimal(100)))
    raw_input = fact["input_tokens"] + fact["cached_tokens"]
    raw_cached = fact["cached_tokens"]
    raw_output = fact["output_tokens"]
    raw_requests = fact["request_count"]
    unit_price = pricing.get("unit_price")
    if unit_price is None:
        unit_price = (
            fact["amount"] / (raw_quantity * share / 100)
            if raw_quantity and share
            else Decimal(0)
        )
    return BillingInvoiceItem(
        resource_category=fact["resource_category"],
        item_name=fact["model"],
        dimension_info={
            **pricing,
            "user_name": fact["user_name"],
            "organization_name": fact["organization_name"],
            "project_name": project_name,
            "operation": fact["operation"],
            "unit": fact["unit"],
            "unit_price": format(money(Decimal(unit_price)), "f"),
            "uncached_input_tokens": fact["input_tokens"],
            "allocation_percent": format(share, "f"),
            "raw_input_tokens": raw_input,
            "raw_cached_tokens": raw_cached,
            "raw_output_tokens": raw_output,
            "raw_request_count": raw_requests,
            "raw_quantity": format(money(raw_quantity), "f"),
            "allocated_input_tokens": scaled_decimal_str(raw_input, share),
            "allocated_cached_tokens": scaled_decimal_str(raw_cached, share),
            "allocated_output_tokens": scaled_decimal_str(raw_output, share),
            "allocated_request_count": scaled_decimal_str(raw_requests, share),
        },
        input_tokens=scaled_int(raw_input, share),
        cached_tokens=scaled_int(raw_cached, share),
        output_tokens=scaled_int(raw_output, share),
        request_count=scaled_int(raw_requests, share),
        quantity=money(raw_quantity * share / 100),
        unit=fact["unit"],
        unit_price=money(Decimal(unit_price)),
        amount=money(fact["amount"]),
    )


def invoice_values(q, org, name, cfg, items, key, fingerprint):
    """计算账单小计、税额与总金额并校验十进制精度边界。"""
    subtotal = sum((item.amount for item in items), Decimal(0))
    tax = cfg.invoice_tax_rate if q.tax_rate is None else q.tax_rate
    validate_decimal(tax, 10, 6)
    valid(tax <= 1, "Invoice tax rate must be between 0 and 1")
    tax_amount = money(subtotal * tax)
    total = subtotal + tax_amount
    validate_decimal(total, 20, 8)
    return dict(
        idempotency_key=key,
        idempotency_fingerprint=fingerprint,
        period_start=q.period_start,
        period_end=q.period_end,
        scope_type=q.scope_type,
        scope_id=q.scope_id,
        scope_name=name,
        owner_principal_id=org,
        currency=cfg.currency,
        subtotal_amount=subtotal,
        tax_rate=tax,
        tax_amount=tax_amount,
        total_amount=total,
        notes=q.notes,
    )


class _SnapshotRetry(Exception):
    """跨并发 REPEATABLE READ 快照命中幂等键冲突时触发外层重开新快照的内部信号。"""


async def insert_invoice(session, ctx, q, cfg, values, items):
    """在单事务内生成唯一账单编号并原子写入账单主表与明细行。"""
    base = f"{cfg.invoice_prefix}-{q.period_start:%Y%m}-{uuid4().hex[:16]}"
    for attempt in range(5):
        number = f"{base}-{attempt}" if attempt else base
        invoice = BillingInvoice(invoice_no=number, **values)
        try:
            async with session.begin_nested():
                session.add(invoice)
                await session.flush()
        except IntegrityError:
            existing = await existing_invoice(
                session,
                ctx,
                q,
                values["idempotency_key"],
                lock=True,
            )
            if existing is not None:
                return existing
            if values["idempotency_key"] is not None and attempt >= 1:
                raise _SnapshotRetry()
            continue
        for item in items:
            item.invoice_id = invoice.id
            session.add(item)
        await commit(session)
        return invoice
    raise HTTPException(409, "Conflicting invoice number")


def _is_serialization_error(exc: DBAPIError) -> bool:
    """识别 PostgreSQL 40001 与 MySQL 1213 序列化/死锁冲突异常以触发重试。"""
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    if code == "40001":
        return True
    args = getattr(orig, "args", ())
    return bool(args and args[0] in ("40001", 1213))


@asynccontextmanager
async def _invoice_snapshot_session(session: AsyncSession):
    """在 PostgreSQL/MySQL 下开启独立 REPEATABLE READ 快照事务以消除跨表读偏斜。"""
    bind = session.get_bind()
    dialect = bind.dialect.name
    async_engine = getattr(session, "bind", None)
    if dialect in ("postgresql", "mysql") and hasattr(async_engine, "connect"):
        async with async_engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="REPEATABLE READ")
            async with AsyncSession(bind=conn, expire_on_commit=False) as snap:
                try:
                    yield snap
                except BaseException:
                    await snap.rollback()
                    raise
        return
    yield session


async def _generate_invoice_once(session, ctx, q, key):
    """在单一数据库快照内完成目标锁定、幂等校验、事实计费汇总与账单落库。"""
    invoice = await existing_invoice(session, ctx, q, key)
    if invoice is None:
        org, name = await invoice_target(session, ctx, q, lock=True)
        fingerprint = invoice_fingerprint(q, org)
        cfg = await engine.settings(session)
        rows = await limits.scoped_facts(
            session,
            Report(start_date=q.period_start, end_date=q.period_end),
            q.scope_type,
            q.scope_id,
            org,
        )
        items = [
            invoice_item(row, name if q.scope_type == "project" else None)
            for row in rows
        ]
        values = invoice_values(q, org, name, cfg, items, key, fingerprint)
        invoice = await insert_invoice(session, ctx, q, cfg, values, items)
    return numeric(await get_invoice_with_items(session, invoice.id, ctx))


@router.post("/invoices/generate")
async def generate(
    q: InvoiceRequest,
    session: SessionDep,
    ctx: TenantContextDep,
    idempotency_header: Annotated[
        Optional[str], Header(alias="Idempotency-Key", min_length=1, max_length=128)
    ] = None,
):
    """在单快照可重复读事务内生成或按幂等键复用指定周期与作用域的不可变账单。"""
    require(manager(ctx))
    valid(
        date.min < q.period_start <= q.period_end < date.max
        and q.scope_type in ("platform", "organization", "user", "project"),
        "Invalid invoice period or scope",
    )
    valid(
        (q.period_end - q.period_start).days <= 1830,
        "Billing invoice period cannot exceed 1830 days",
    )
    key = invoice_key(q, idempotency_header)
    for attempt in range(4):
        try:
            async with _invoice_snapshot_session(session) as snap_session:
                return await _generate_invoice_once(snap_session, ctx, q, key)
        except (_SnapshotRetry, DBAPIError) as exc:
            if isinstance(exc, DBAPIError) and not _is_serialization_error(exc):
                raise
            if attempt == 3:
                raise HTTPException(
                    409, "Invoice generation conflict; please retry"
                ) from exc
            await asyncio.sleep(0.05 * (attempt + 1))


async def get_invoice_with_items(session, id: int, ctx: TenantContext) -> dict:
    """使用单条 LEFT OUTER JOIN 在同一快照内读取账单主表与冻结明细列表。"""
    stmt = (
        select(BillingInvoice, BillingInvoiceItem)
        .outerjoin(
            BillingInvoiceItem,
            BillingInvoiceItem.invoice_id == BillingInvoice.id,
        )
        .where(BillingInvoice.id == id)
        .order_by(BillingInvoiceItem.id)
    )
    pairs = (await session.exec(stmt)).all()
    if not pairs:
        raise HTTPException(404, "Billing record not found")
    invoice = pairs[0][0]
    require(visible(ctx, invoice))
    items = [item.model_dump() for _, item in pairs if item is not None]
    return dict(**invoice_dump(invoice), items=items)


@router.get("/invoices/{id}")
async def invoice_detail(id: int, session: SessionDep, ctx: TenantContextDep):
    """查询单张账单详情及其冻结明细列表。"""
    return numeric(await get_invoice_with_items(session, id, ctx))


@router.patch("/invoices/{id}/status")
async def invoice_status(
    id: int, data: dict, session: SessionDep, ctx: TenantContextDep
):
    """按状态机校验并流转账单状态，提交后刷新返回最新记录。"""
    require(manager(ctx))
    invoice = await get(session, BillingInvoice, id, ctx, True)
    target = data.get("status")
    valid(
        isinstance(target, str) and target in TRANSITIONS.get(invoice.status, ()),
        "Invalid invoice status transition",
    )
    now = utc_now()
    updates = {"status": target, "updated_at": now}
    if target in ("paid", "issued"):
        updates[target + "_at"] = now
    result = await session.exec(
        sql_update(BillingInvoice)
        .where(BillingInvoice.id == id, BillingInvoice.status == invoice.status)
        .values(**updates)
    )
    if not result.rowcount:
        raise HTTPException(409, "Invoice status changed")
    await commit(session)
    await session.refresh(invoice)
    return numeric(invoice_dump(invoice))


@router.delete("/invoices/{id}")
async def delete_invoice(id: int, session: SessionDep, ctx: TenantContextDep):
    """删除草稿或已作废状态的账单及关联明细行。"""
    require(manager(ctx))
    invoice = await get(session, BillingInvoice, id, ctx, True)
    valid(
        invoice.status in ("draft", "void"),
        "Only draft or void invoices may be deleted",
    )
    result = await session.exec(
        sql_delete(BillingInvoice).where(
            BillingInvoice.id == id, BillingInvoice.status == invoice.status
        )
    )
    if not result.rowcount:
        raise HTTPException(409, "Invoice status changed")
    await session.exec(
        sql_delete(BillingInvoiceItem).where(BillingInvoiceItem.invoice_id == id)
    )
    await commit(session)
    return {}


@router.get("/invoices/{id}/export")
async def export_invoice(
    id: int,
    session: SessionDep,
    ctx: TenantContextDep,
    format: Literal["csv", "html"] = "csv",
):
    """导出单张账单的 CSV 或带 CSP 防护的 HTML 文件。"""
    invoice = await get_invoice_with_items(session, id, ctx)

    def rows():
        for key in (
            "invoice_no",
            "scope_name",
            "period_start",
            "period_end",
            "currency",
            "notes",
        ):
            yield [key, invoice[key]]
        yield ["Item", "Quantity", "Unit", "Unit Price", "Amount"]
        for item in invoice["items"]:
            yield [
                item[key]
                for key in ("item_name", "quantity", "unit", "unit_price", "amount")
            ]
        for key in ("subtotal_amount", "tax_amount", "total_amount"):
            yield [key, invoice[key]]

    if format == "csv":
        return engine.csv_response(["Invoice"], rows())
    cells = "".join(
        "<tr>"
        + "".join(
            "<td>" + escape(str(v) if v is not None else "", quote=True) + "</td>"
            for v in row
        )
        + "</tr>"
        for row in rows()
    )
    html_prefix = (
        '<!doctype html><meta charset="utf-8"><title>Invoice</title>'
        "<style>body{font:16px system-ui;margin:3em}"
        "td{padding:.5em;border-bottom:1px solid #ccc}</style>"
        "<h1>Invoice</h1><table>"
    )
    csp = "default-src 'none'; style-src 'unsafe-inline'; img-src data:;"
    return HTMLResponse(
        html_prefix + cells + "</table>",
        headers={
            "Content-Security-Policy": csp,
            "Content-Disposition": 'attachment; filename="invoice.html"',
        },
    )
