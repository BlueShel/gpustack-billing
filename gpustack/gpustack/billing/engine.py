"""企业级计费核心引擎：计价匹配、汇率换算、多维汇总、分摊拆账与安全导出。"""

import csv
import hashlib
import io
import json
import logging
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from itertools import chain, islice
from typing import Optional

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    func,
    or_,
    literal,
    select as sql_select,
    union_all,
)
from sqlmodel import select

from gpustack.billing.schemas import (
    BillingCostAllocation,
    BillingPricingRule,
    BillingProject,
    BillingSettings,
)
from gpustack.schemas.metered_usage import MeteredUsage, MeteredUsageArchive
from gpustack.schemas.model_routes import ModelRoute, effective_route_name
from gpustack.schemas.model_usage import ModelUsage, OperationEnum
from gpustack.schemas.model_usage_details import (
    ModelUsageDetails,
    ModelUsageDetailsArchive,
)
from gpustack.schemas.principals import OrgRole, PrincipalType
from gpustack.schemas.principals import Principal, platform_principal_id
from gpustack.utils.rollup_tz import resolve_rollup_tz

logger = logging.getLogger(__name__)

ZERO = Decimal(0)
CATEGORIES = {
    "llm_token": "token_cost",
    "gpu_instance": "gpu_instance_cost",
    "cpu_instance": "cpu_instance_cost",
    "persistent_volume": "storage_cost",
}
METERED_CATEGORIES = ("gpu_instance", "cpu_instance", "persistent_volume")
PER_REQUEST = {"audio_speech", "audio_transcription", "image_generation"}
# 核心 Alembic 迁移将明细表 operation 建为 VARCHAR(32)，枚举绑定在 PG17 会因类型不匹配报错。
PER_REQUEST_OPERATION_VALUES = tuple(
    sorted(
        {
            *PER_REQUEST,
            *(OperationEnum[name.upper()].name for name in PER_REQUEST),
            *(OperationEnum[name.upper()].value for name in PER_REQUEST),
        }
    )
)
USAGE_COLUMNS = (
    "id",
    "date",
    "model_id",
    "model_name",
    "model_route_id",
    "model_route_name",
    "provider_id",
    "provider_name",
    "provider_type",
    "consumer_principal_id",
    "consumer_name",
    "user_id",
    "user_name",
    "api_key_id",
    "api_key_name",
    "access_key",
    "operation",
    "prompt_token_count",
    "prompt_cached_token_count",
    "completion_token_count",
    "request_count",
)
METERED_UNION_COLUMNS = (
    "id",
    "bucket_start",
    "meter_key",
    "resource_type",
    "resource_name",
    "sku",
    "sku_count",
    "instance_type_name",
    "quantity",
    "creator_id",
    "creator_name",
    "consumer_principal_id",
    "consumer_name",
)
METERED_GROUP_COLUMNS = (
    "bucket_start",
    "meter_key",
    "resource_type",
    "resource_name",
    "sku",
    "instance_type_name",
    "creator_id",
    "creator_name",
    "consumer_principal_id",
    "consumer_name",
)
DETAIL_KEY_COLUMNS = (
    "model_id",
    "model_name",
    "model_route_id",
    "consumer_principal_id",
    "user_id",
    "api_key_id",
    "access_key",
    "provider_id",
    "provider_name",
    "provider_type",
    "operation",
)
DETAIL_UNION_COLUMNS = (
    "id",
    "date",
    "completed_at",
    "completed",
    *DETAIL_KEY_COLUMNS,
)


def platform_admin(ctx):
    """判断当前调用主体是否为人类平台管理员。"""
    return ctx.is_platform_admin and ctx.user.kind == PrincipalType.USER


def owner(ctx):
    """判断当前调用主体是否为非个人作用域下的组织所有者。"""
    return (
        ctx.user.kind == PrincipalType.USER
        and ctx.org_role == OrgRole.OWNER
        and not ctx.current_is_personal_scope
        and ctx.current_principal_id is not None
    )


async def settings(session):
    """读取全局计费配置，缺失时回退为内存默认配置对象。"""
    return await session.get(BillingSettings, 1) or BillingSettings()


def convert(amount, source, target, rate):
    """按给定 USD/CNY 汇率在原币种与目标币种间进行高精度换算。"""
    if source == target:
        return amount
    return amount * rate if source == "USD" else amount / rate


def normalize_operation(operation):
    """规范化推理操作枚举与历史拼写，确保各表关联键一致。"""
    if operation is None:
        return None
    op = (operation.value if hasattr(operation, "value") else str(operation)).lower()
    return "audio_transcription" if op == "audit_transcription" else op


def as_utc(value: datetime) -> datetime:
    """将日期时间规范化为带 UTC 时区的 aware datetime。"""
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def is_pricing_boundary_aligned(category: str, value, tz=None) -> bool:
    """校验定价规则边界是否严格对齐 Token 本地零点或算力存储 UTC 整点。"""
    if value is None:
        return True
    utc_val = as_utc(value)
    if category == "llm_token":
        local_val = utc_val.astimezone(tz or resolve_rollup_tz())
        return (
            local_val.hour,
            local_val.minute,
            local_val.second,
            local_val.microsecond,
        ) == (0, 0, 0, 0)
    return (utc_val.minute, utc_val.second, utc_val.microsecond) == (0, 0, 0)


def _rule_boundaries_aligned(rule, tz) -> bool:
    """判断定价规则的起止生效时间是否均对齐所属资源桶边界。"""
    return is_pricing_boundary_aligned(
        rule.resource_category, rule.effective_from, tz
    ) and is_pricing_boundary_aligned(rule.resource_category, rule.effective_to, tz)


def _rule_matches_scope(rule, fact) -> bool:
    """判断规则在资源类别、操作与模型/SKU 维度是否覆盖该计费事实。"""
    if rule.resource_category != fact["resource_category"]:
        return False
    if rule.operation and rule.operation != fact["operation"]:
        return False
    if rule.model_route_id is not None:
        return rule.model_route_id == fact["model_route_id"]
    return rule.match_key == "*" or rule.match_key in fact["match_keys"]


def _boundary_in_bucket(bound, start: datetime, end: datetime) -> bool:
    """判断非空时间边界是否落在当前计费桶半开区间内。"""
    if bound is None:
        return False
    return start <= as_utc(bound) < end


def _has_unaligned_pricing_boundary(fact, rules, matched_rule, tz) -> bool:
    """防御性检测运行期库中存在的非对齐定价规则边界并记录错误日志。"""
    if matched_rule is not None and not _rule_boundaries_aligned(matched_rule, tz):
        logger.error(
            "Pricing rule %s (%s) has unaligned effective boundaries",
            matched_rule.id,
            matched_rule.name,
        )
        return True
    start = as_utc(fact["instant"])
    end = (
        utc_boundary(fact["date"] + timedelta(days=1), tz)
        if fact["resource_category"] == "llm_token"
        else start + timedelta(hours=1)
    )
    for rule in rules:
        if _rule_matches_scope(rule, fact) and not _rule_boundaries_aligned(rule, tz):
            if _boundary_in_bucket(rule.effective_from, start, end) or (
                _boundary_in_bucket(rule.effective_to, start, end)
            ):
                logger.error(
                    "Pricing rule %s (%s) crosses bucket with unaligned boundary",
                    rule.id,
                    rule.name,
                )
                return True
    return False


def rank(rule, fact):
    """计算定价规则对单条计费事实的生效性与匹配特异度分值，不匹配返回 -1。"""
    if rule.resource_category != fact["resource_category"]:
        return -1
    if rule.operation and rule.operation != fact["operation"]:
        return -1
    instant = as_utc(fact["instant"])
    if rule.effective_from and instant < as_utc(rule.effective_from):
        return -1
    if rule.effective_to and instant >= as_utc(rule.effective_to):
        return -1
    if rule.model_route_id is not None:
        if rule.model_route_id != fact["model_route_id"]:
            return -1
        return 4 if rule.operation else 3
    if rule.match_key == "*":
        return 1 if rule.operation else 0
    if rule.match_key in fact["match_keys"]:
        return 3 if rule.operation else 2
    return -1


def _rule_unit_price(rule, key, default_key, config):
    """将命中的规则单价或兜底配置单价折算到结算币种。"""
    if rule is not None:
        return convert(
            getattr(rule, key),
            rule.currency,
            config.currency,
            config.usd_to_cny_rate,
        )
    if config.allow_unpriced_fallback and default_key:
        return getattr(config, default_key)
    return ZERO


def _apply_per_request_pricing(fact, per_request_price):
    """处理按次计费口径、丢失明细告警及纯按次操作的数量单位切换。"""
    rollup_requests = fact["request_count"]
    completed_requests = fact["completed_requests"]
    detail_requests = fact.get("detail_requests", 0)
    source = fact.get("per_request_source", "details")
    fact["pricing"]["per_request_source"] = source
    warning = None
    if source == "rollup_fallback":
        warning = "rollup_fallback_without_details"
    elif detail_requests < rollup_requests or completed_requests > rollup_requests:
        warning = "details_coverage_incomplete"
        logger.warning(
            "Incomplete or mismatched details for %s "
            "(rollup=%s, details=%s, completed=%s)",
            fact["model"],
            rollup_requests,
            detail_requests,
            completed_requests,
        )
    if warning:
        fact["pricing"]["reconciliation_warning"] = warning
    fact["request_count"] = min(completed_requests, rollup_requests)
    if not fact["quantity"]:
        fact["unit"] = "requests"
        fact["quantity"] = Decimal(fact["request_count"])
        fact["pricing"]["unit_price"] = str(per_request_price)


def price(fact, rules, config, tz=None):
    """按特异度、优先级与规则 ID 选出最佳规则或兜底单价，计算单条事实金额。"""
    matches = [
        (score, r.priority, r.id, r) for r in rules if (score := rank(r, fact)) >= 0
    ]
    rule = max(matches)[-1] if matches else None
    fact["pricing"] = {"pricing_rule_name": rule.name if rule else None}
    cat = fact["resource_category"]
    if cat == "llm_token":
        prices = {
            key: _rule_unit_price(rule, key, "default_" + key, config)
            for key in (
                "input_price_per_1m",
                "cached_input_price_per_1m",
                "output_price_per_1m",
            )
        }
        prices["per_request_price"] = _rule_unit_price(
            rule, "per_request_price", None, config
        )
        fact["pricing"].update({key: str(value) for key, value in prices.items()})
        if fact["operation"] in PER_REQUEST and prices["per_request_price"] > 0:
            _apply_per_request_pricing(fact, prices["per_request_price"])
        amount = (
            fact["input_tokens"] * prices["input_price_per_1m"]
            + fact["cached_tokens"] * prices["cached_input_price_per_1m"]
            + fact["output_tokens"] * prices["output_price_per_1m"]
        ) / 1_000_000
        total = amount + fact["request_count"] * prices["per_request_price"]
    else:
        fallback = {
            "gpu_instance": "default_gpu_hour_price",
            "cpu_instance": "default_cpu_unit_hour_price",
            "persistent_volume": "default_storage_gb_day_price",
        }
        unit_price = _rule_unit_price(rule, "unit_price", fallback[cat], config)
        fact["pricing"]["unit_price"] = str(unit_price)
        total = fact["quantity"] * unit_price
    if _has_unaligned_pricing_boundary(fact, rules, rule, tz or resolve_rollup_tz()):
        fact["pricing"]["reconciliation_warning"] = "unaligned_pricing_boundary"
    return total


def _coerce_day(value) -> date:
    """将 SQL 聚合返回的日期或字符串规范化为 Python date 对象。"""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    return date.fromisoformat(str(value)[:10])


def usage_key(row):
    """构造模型日汇总记录与明细表共享的十二元组自然关联键。"""
    raw_day = getattr(row, "day", None)
    if raw_day is None:
        raw_day = row.date
    return (
        _coerce_day(raw_day),
        row.model_id,
        row.model_name,
        row.model_route_id,
        row.consumer_principal_id,
        row.user_id,
        row.api_key_id,
        row.access_key,
        row.provider_id,
        row.provider_name,
        row.provider_type,
        normalize_operation(row.operation),
    )


def _allocate_detail_counts(key, requests, detail_counts, remaining_rows):
    """在共享同一关联键的汇总行之间按序确定性分配已完成数与总明细数。"""
    remaining_rows[key] -= 1
    is_last = remaining_rows[key] <= 0
    bucket = detail_counts.setdefault(key, [0, 0])
    rem_completed, rem_total = bucket
    if is_last:
        bucket[0] = 0
        bucket[1] = 0
        return rem_completed, rem_total
    alloc_total = min(rem_total, requests)
    alloc_completed = min(rem_completed, alloc_total)
    bucket[0] = rem_completed - alloc_completed
    bucket[1] = rem_total - alloc_total
    return alloc_completed, alloc_total


def token_fact(row, detail_counts, remaining_rows, history_start, tz):
    """将模型 Token 用量行转换为标准计费事实，扣除缓存 Token 并限幅校验。"""
    op = normalize_operation(row.operation)
    total = max(0, row.prompt_token_count)
    cached = min(total, max(0, row.prompt_cached_token_count))
    output = max(0, row.completion_token_count)
    if row.prompt_cached_token_count > row.prompt_token_count:
        logger.warning("Cached input exceeds total input for usage row %s", row.id)
    requests = max(0, row.request_count)
    # 在明细记录开始前，历史日汇总是唯一的请求数来源。
    use_fallback = bool(history_start and row.date < history_start)
    if use_fallback:
        completed_count, detail_count = requests, requests
    else:
        completed_count, detail_count = _allocate_detail_counts(
            usage_key(row), requests, detail_counts, remaining_rows
        )
    return dict(
        date=row.date,
        instant=utc_boundary(row.date, tz),
        model_route_id=row.model_route_id,
        model=row.model_route_name or row.model_name,
        match_keys=(row.model_route_name, row.model_name),
        route_allocation_keys=(
            (row.model_route_name,)
            if row.model_route_id is not None or row.model_route_name
            else (row.model_name,)
        ),
        user=row.user_id,
        user_name=row.user_name,
        organization=row.consumer_principal_id,
        organization_name=row.consumer_name,
        api_key=row.api_key_id,
        api_key_name=row.api_key_name,
        resource_category="llm_token",
        operation=op,
        input_tokens=total - cached,
        cached_tokens=cached,
        output_tokens=output,
        completed_requests=completed_count,
        detail_requests=detail_count,
        per_request_source="rollup_fallback" if use_fallback else "details",
        request_count=requests,
        quantity=Decimal(total + output),
        unit="tokens",
    )


def _to_decimal(value) -> Decimal:
    """将数据库聚合数值安全转换为高精度 Decimal。"""
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value or 0))


def metered_fact(row, tz):
    """将 SQL 聚合后的算力实例与存储容量行转换为标准计费事实。"""
    storage = row.meter_key == "storage.capacity"
    bucket_start = as_utc(row.bucket_start)
    qty = (
        _to_decimal(row.total_quantity) / 1024 / 86400
        if storage
        else _to_decimal(row.total_weighted_quantity) / 3600
    )
    return dict(
        date=bucket_start.astimezone(tz).date(),
        instant=bucket_start,
        model_route_id=None,
        model=row.instance_type_name or row.sku or row.resource_name,
        match_keys=(row.sku, row.instance_type_name),
        user=row.creator_id,
        user_name=row.creator_name,
        organization=row.consumer_principal_id,
        organization_name=row.consumer_name,
        api_key=None,
        api_key_name=None,
        resource_category=row.resource_type,
        operation=None,
        input_tokens=0,
        cached_tokens=0,
        output_tokens=0,
        request_count=0,
        quantity=qty,
        unit={
            "gpu_instance": "gpu_hours",
            "cpu_instance": "unit_hours",
            "persistent_volume": "gib_days",
        }[row.resource_type],
    )


def utc_boundary(day, tz):
    """将本地业务日零点边界转换为对应的 UTC 时间点。"""
    if day == date.min:
        return datetime.min.replace(tzinfo=timezone.utc)
    return datetime.combine(day, time.min, tz).astimezone(timezone.utc)


def build_billing_fact_scope(ctx, scope, actor, consumer):
    """统一按消费方及实际操作者限制计费事实。"""
    if ctx is None:
        return ()
    own_usage = actor == ctx.user.id
    if ctx.current_is_personal_scope:
        return (own_usage, or_(consumer == ctx.user.id, consumer.is_(None)))
    if platform_admin(ctx) and ctx.current_principal_id is None:
        return (own_usage,) if scope == "self" else ()
    organization = consumer == ctx.current_principal_id
    if ctx.current_principal_id is None:
        return (own_usage, consumer.is_(None))
    if scope == "self" or not (platform_admin(ctx) or owner(ctx)):
        return (organization, own_usage)
    return (organization,)


def _time_window_condition(model, report, tz, *, meter, details):
    """构造实时或归档计量表的时间窗口过滤条件。"""
    if not (meter or details):
        return model.date.between(report.start_date, report.end_date)
    field = model.bucket_start if meter else model.completed_at
    start = utc_boundary(report.start_date, tz)
    end = utc_boundary(report.end_date + timedelta(days=1), tz)
    window = and_(field >= start, field < end)
    if not details:
        return window
    # 按次明细需同时保留未完成记录，用于区分正常未完成与明细丢失异常。
    return or_(
        window,
        and_(
            field.is_(None),
            model.date.between(report.start_date, report.end_date),
        ),
    )


def _dimension_conditions(model, dimensions, *, meter, actor, consumer):
    """将作用域附加维度参数转换为 SQL 过滤条件列表。"""
    if not dimensions:
        return []
    columns = {
        "user": actor,
        "organization": consumer,
        "personal_consumer": consumer,
    }
    if not meter:
        columns["api_key"] = model.api_key_id
    conditions = []
    for key, value in dimensions.items():
        if key not in columns:
            return None
        col = columns[key]
        if key == "personal_consumer":
            conditions.append(or_(col == value, col.is_(None)))
        else:
            conditions.append(col == value)
    return conditions


def _pushdown_filter_conditions(model, filters, *, meter, actor, consumer):
    """将报表通用筛选条件直接下推到 SQL WHERE 子句。"""
    conditions = []
    if filters.user_ids:
        conditions.append(actor.in_(filters.user_ids))
    if filters.organization_ids:
        conditions.append(consumer.in_(filters.organization_ids))
    if filters.api_key_ids and not meter:
        conditions.append(model.api_key_id.in_(filters.api_key_ids))
    if filters.model_names and model not in (
        ModelUsageDetails,
        ModelUsageDetailsArchive,
    ):
        if meter:
            conditions.append(
                or_(
                    model.instance_type_name.in_(filters.model_names),
                    model.sku.in_(filters.model_names),
                    model.resource_name.in_(filters.model_names),
                )
            )
        else:
            conditions.append(
                or_(
                    model.model_route_name.in_(filters.model_names),
                    model.model_name.in_(filters.model_names),
                )
            )
    if meter and filters.resource_categories:
        metered_cats = [
            c for c in filters.resource_categories if c in METERED_CATEGORIES
        ]
        conditions.append(model.resource_type.in_(metered_cats))
    return conditions


def _billable_meter_condition(model):
    """限定支持计费的资源与计量方式组合。"""
    return or_(
        and_(
            model.meter_key == "instance.uptime",
            model.resource_type.in_(("gpu_instance", "cpu_instance")),
        ),
        and_(
            model.meter_key == "storage.capacity",
            model.resource_type == "persistent_volume",
        ),
    )


def _detail_column(model, col: str):
    """明细表 operation 在核心迁移中为 VARCHAR(32)，投影为字符串避免方言枚举转换异常。"""
    attr = getattr(model, col)
    return cast(attr, String(64)).label(col) if col == "operation" else attr


def _build_fact_query(model, report, ctx, tz, dimensions, columns=None):
    """构造单张事实表（或 UNION ALL 分支）的完整过滤查询语句。"""
    meter = model in (MeteredUsage, MeteredUsageArchive)
    details = model in (ModelUsageDetails, ModelUsageDetailsArchive)
    actor = model.creator_id if meter else model.user_id
    consumer = model.consumer_principal_id
    dim_conds = _dimension_conditions(
        model, dimensions, meter=meter, actor=actor, consumer=consumer
    )
    if dim_conds is None:
        return None
    projection = (
        select(
            *(
                _detail_column(model, col) if details else getattr(model, col)
                for col in columns
            )
        )
        if columns
        else select(model)
    )
    query = projection.where(
        _time_window_condition(model, report, tz, meter=meter, details=details)
    )
    if meter:
        query = query.where(_billable_meter_condition(model))
    query = query.where(*build_billing_fact_scope(ctx, report.scope, actor, consumer))
    query = query.where(*dim_conds)
    return query.where(
        *_pushdown_filter_conditions(
            model, report.filters, meter=meter, actor=actor, consumer=consumer
        )
    )


def _prefer_archived_rows(queries, archive_model, hot_model, *value_columns):
    """按主键保留归档记录，并在同一快照识别冷热表数值冲突。"""
    archive_query, hot_query = queries
    # 归档版本若已移出当前筛选范围，热版本也不能用于计费。
    archived = select(archive_model.id).where(archive_model.id == hot_model.id).exists()
    eligible = (
        archive_query.with_only_columns(archive_model.id)
        .where(archive_model.id == hot_model.id)
        .exists()
    )
    queries = (archive_query, hot_query.where(or_(~archived, eligible)))
    merged = union_all(
        *(
            query.add_columns(literal(index).label("_src_prio"))
            for index, query in enumerate(queries)
        )
    ).subquery()
    partition = {"partition_by": merged.c.id}
    conflicts = [
        func.min(merged.c[name]).over(**partition)
        != func.max(merged.c[name]).over(**partition)
        for name in value_columns
    ]
    ranked = select(
        *merged.c,
        func.row_number()
        .over(**partition, order_by=merged.c._src_prio.asc())
        .label("_rn"),
        case((or_(*conflicts), 1), else_=0).label("_conflict"),
    ).subquery()
    return select(*ranked.c).where(ranked.c._rn == 1).subquery()


def _log_archive_conflicts(rows, table):
    """记录冷热表主键冲突数，供归档对账排查。"""
    conflicts = sum(row.archive_conflicts or 0 for row in rows)
    if conflicts:
        logger.warning(
            "Billing found %s conflicting archived IDs in %s", conflicts, table
        )


async def _metered_rows(session, report, ctx, tz, dimensions):
    """通过单条 SQL 按主键优先保留归档行与外层 GROUP BY 聚合查询算力及存储计量行。"""
    queries = [
        q
        for m in (MeteredUsageArchive, MeteredUsage)
        if (
            q := _build_fact_query(
                m, report, ctx, tz, dimensions, METERED_UNION_COLUMNS
            )
        )
        is not None
    ]
    if len(queries) != 2:
        return []
    dedup = _prefer_archived_rows(
        queries, MeteredUsageArchive, MeteredUsage, "quantity", "sku_count"
    )
    group_cols = [getattr(dedup.c, col) for col in METERED_GROUP_COLUMNS]
    stmt = select(
        *group_cols,
        func.sum(dedup.c._conflict).label("archive_conflicts"),
        func.sum(dedup.c.quantity).label("total_quantity"),
        func.sum(dedup.c.quantity * dedup.c.sku_count).label("total_weighted_quantity"),
    ).group_by(*group_cols)
    rows = (await session.exec(stmt)).all()
    _log_archive_conflicts(rows, "metered_usage")
    return rows


async def _usage_rows(session, report, ctx, tz, dimensions):
    """仅投影计费必需列并按主键升序查询模型日汇总表。"""
    query = _build_fact_query(ModelUsage, report, ctx, tz, dimensions, USAGE_COLUMNS)
    if query is None:
        return ()
    return (await session.exec(query.order_by(ModelUsage.id.asc()))).all()


def _selected_detail_keys(dedup, report, ctx, tz, dimensions):
    """按命中的日汇总标识选择明细，保留改名前后的展示名快照。"""
    keys = ("date", "model_route_id", "model_id", "model_name")
    usage = _build_fact_query(ModelUsage, report, ctx, tz, dimensions, keys).subquery()
    return (
        select(literal(1))
        .select_from(usage)
        .where(
            *(
                getattr(usage.c, key).is_not_distinct_from(getattr(dedup.c, key))
                for key in keys
            )
        )
        .correlate(dedup)
        .exists()
    )


async def _completed_requests(session, report, ctx, tz, dimensions, token_rows):
    """单条 SQL 按主键优先保留归档行并按十二元组聚合统计已完成与总明细请求数。"""
    min_subq = union_all(
        select(func.min(ModelUsageDetails.date).label("date")),
        select(func.min(ModelUsageDetailsArchive.date).label("date")),
    ).subquery()
    raw_min = (await session.exec(select(func.min(min_subq.c.date)))).one()
    history_start = _coerce_day(raw_min) if raw_min is not None else None
    queries = [
        q
        for m in (ModelUsageDetailsArchive, ModelUsageDetails)
        if (
            q := _build_fact_query(m, report, ctx, tz, dimensions, DETAIL_UNION_COLUMNS)
        )
        is not None
    ]
    if len(queries) != 2:
        return {}, history_start
    queries = [
        query.add_columns(
            case((model.completed.is_(True), 1), else_=0).label("completed_value")
        )
        for query, model in zip(queries, (ModelUsageDetailsArchive, ModelUsageDetails))
    ]
    dedup = _prefer_archived_rows(
        queries, ModelUsageDetailsArchive, ModelUsageDetails, "completed_value"
    )
    # 采集端以同一汇总时区写入两张表的日期，避免按当前偏移重算历史日期。
    day_expr = dedup.c.date.label("day")
    group_cols = [day_expr, *(getattr(dedup.c, col) for col in DETAIL_KEY_COLUMNS)]
    stmt = select(
        *group_cols,
        func.sum(dedup.c._conflict).label("archive_conflicts"),
        func.count().label("total_details"),
        func.sum(case((dedup.c.completed.is_(True), 1), else_=0)).label(
            "completed_details"
        ),
    ).group_by(*group_cols)
    if report.filters.model_names:
        stmt = stmt.where(_selected_detail_keys(dedup, report, ctx, tz, dimensions))
    return _detail_counts((await session.exec(stmt)).all(), token_rows), history_start


def _detail_counts(rows, token_rows):
    """按规范关联键合并请求计数，并记录归档冲突。"""
    counts = {}
    selected_keys = {usage_key(row) for row in token_rows}
    _log_archive_conflicts(rows, "model_usage_details")
    for row in rows:
        key = usage_key(row)
        if key not in selected_keys:
            continue
        entry = counts.setdefault(key, [0, 0])
        entry[0] += int(row.completed_details or 0)
        entry[1] += int(row.total_details or 0)
    return counts


def _need_token_facts(report) -> bool:
    """判断当前筛选条件是否需要查询模型 Token 日汇总事实。"""
    cats = report.filters.resource_categories
    return not cats or "llm_token" in cats


def _need_metered_facts(report, dimensions) -> bool:
    """判断当前筛选与维度条件是否需要查询算力及存储计量事实。"""
    if report.filters.api_key_ids or (dimensions and "api_key" in dimensions):
        return False
    cats = report.filters.resource_categories
    return not cats or any(c in METERED_CATEGORIES for c in cats)


async def facts(session, report, ctx=None, dimensions=None):
    """汇总 Token、按次及算力存储全部计费事实，应用多维过滤并完成定价计算。"""
    config = await settings(session)
    tz = resolve_rollup_tz()
    rules = (
        await session.exec(select(BillingPricingRule).where(BillingPricingRule.enabled))
    ).all()
    result = []
    if _need_token_facts(report):
        token_rows = await _usage_rows(session, report, ctx, tz, dimensions)
        detail_counts, earliest = ({}, None)
        if any(r.per_request_price for r in rules) and token_rows:
            detail_counts, earliest = await _completed_requests(
                session, report, ctx, tz, dimensions, token_rows
            )
        remaining_rows = Counter(
            usage_key(r) for r in token_rows if not (earliest and r.date < earliest)
        )
        result.extend(
            token_fact(r, detail_counts, remaining_rows, earliest, tz)
            for r in token_rows
        )
    if _need_metered_facts(report, dimensions):
        metered_rows = await _metered_rows(session, report, ctx, tz, dimensions)
        result.extend(metered_fact(r, tz) for r in metered_rows)
    filters = report.filters
    result = [
        f
        for f in result
        if all(
            not values or f[key] in values
            for key, values in (
                ("model", filters.model_names),
                ("user", filters.user_ids),
                ("organization", filters.organization_ids),
                ("api_key", filters.api_key_ids),
                ("resource_category", filters.resource_categories),
            )
        )
    ]
    for f in result:
        f["amount"] = price(f, rules, config, tz)
    return result


async def first_billing_day(session, tz):
    """查询首个有用量的日期，跳过总计预算的空历史区间。"""
    usage = (await session.exec(select(func.min(ModelUsage.date)))).one()
    first_days = [usage] if usage is not None else []
    metered = union_all(
        *(
            select(func.min(table.bucket_start).label("bucket_start"))
            for table in (MeteredUsageArchive, MeteredUsage)
        )
    ).subquery()
    bucket = (await session.exec(select(func.min(metered.c.bucket_start)))).one()
    if bucket is not None:
        first_days.append(as_utc(bucket).astimezone(tz).date())
    return min(first_days, default=None)


def _historical_usage_queries(sealed_end, tz):
    """构造覆盖价格、归属、分摊维度及按次配对顺序的历史查询。"""
    boundary = utc_boundary(sealed_end + timedelta(days=1), tz)
    yield ModelUsage.__tablename__, (
        select(*(getattr(ModelUsage, column) for column in USAGE_COLUMNS))
        .where(ModelUsage.date <= sealed_end)
        .order_by(ModelUsage.id.asc())
    )
    yield "model_usage_details:effective", _detail_history_watermark(
        sealed_end, boundary
    )
    for model in (ModelUsageDetails, ModelUsageDetailsArchive):
        yield f"{model.__tablename__}:min_date", sql_select(
            func.min(model.date).label("earliest")
        )
    yield "metered_usage:effective", _meter_history_watermark(boundary)


def _detail_history_watermark(sealed_end, boundary):
    """先按主键保留归档明细，再聚合有效按次用量。"""
    dimensions = ("date", *DETAIL_KEY_COLUMNS)
    queries = [
        select(
            model.id,
            *(_detail_column(model, key) for key in dimensions),
            case((model.completed.is_(True), 1), else_=0).label("completed_value"),
        ).where(
            # 兼容 PG17 核心迁移的 VARCHAR(32) 与 SQLModel 默认枚举名，避免枚举强转报错。
            cast(model.operation, String(64)).in_(PER_REQUEST_OPERATION_VALUES),
            or_(
                model.completed_at < boundary,
                and_(model.completed_at.is_(None), model.date <= sealed_end),
            ),
        )
        for model in (ModelUsageDetailsArchive, ModelUsageDetails)
    ]
    dedup = _prefer_archived_rows(
        queries, ModelUsageDetailsArchive, ModelUsageDetails, "completed_value"
    )
    columns = [dedup.c[key] for key in dimensions]
    return select(*columns, func.count(), func.sum(dedup.c.completed_value)).group_by(
        *columns
    )


def _meter_history_watermark(boundary):
    """先按主键保留归档资源桶，再汇总有效计量值。"""
    dimensions = tuple(
        key
        for key in METERED_GROUP_COLUMNS
        if key not in ("creator_name", "consumer_name")
    )
    queries = [
        select(
            model.id,
            *(getattr(model, key) for key in dimensions),
            model.quantity,
            model.sku_count,
        ).where(model.bucket_start < boundary, _billable_meter_condition(model))
        for model in (MeteredUsageArchive, MeteredUsage)
    ]
    dedup = _prefer_archived_rows(
        queries, MeteredUsageArchive, MeteredUsage, "quantity", "sku_count"
    )
    columns = [dedup.c[key] for key in dimensions]
    return select(
        *columns,
        func.count(),
        func.sum(dedup.c.quantity),
        func.sum(dedup.c.quantity * dedup.c.sku_count),
    ).group_by(*columns)


def _watermark_value(value):
    """将跨方言返回的计费值规范化为可稳定排序的字符串。"""
    value = getattr(value, "value", value)
    if isinstance(value, datetime):
        return as_utc(value).isoformat()
    if isinstance(value, Decimal):
        return (
            str(int(value))
            if value == value.to_integral_value()
            else format(value, "f").rstrip("0")
        )
    return None if value is None else str(value)


async def historical_usage_watermark(session, sealed_end: date, tz) -> str:
    """按完整计费维度计算历史用量稳定摘要，检测等量重新归属。"""
    digest = hashlib.sha256()
    for name, query in _historical_usage_queries(sealed_end, tz):
        result = await session.exec(query)
        rows = (
            json.dumps([_watermark_value(value) for value in row], ensure_ascii=True)
            for row in result
        )
        # 保留日汇总主键顺序，其他查询的聚合行仍需规范化排序。
        if name != ModelUsage.__tablename__:
            rows = sorted(rows)
        digest.update(name.encode("ascii") + b"\n")
        for row in rows:
            digest.update(row.encode("ascii") + b"\n")
    return digest.hexdigest()


async def accumulate_billing_amount(start, end, load_facts):
    """分日块累加金额，避免将整个预算周期的用量同时载入内存。"""
    total = ZERO
    while start <= end:
        chunk_end = min(start + timedelta(days=30), end)
        rows = await load_facts(start, chunk_end)
        total += sum((row["amount"] for row in rows), ZERO)
        start = chunk_end + timedelta(days=1)
    return total


def metrics(facts):
    """将计费事实列表聚合成成本、Token、请求与算力存储统计指标。"""
    result = dict.fromkeys(
        [
            *CATEGORIES.values(),
            "total_cost",
            "compute_cost",
            "prompt_tokens",
            "cached_tokens",
            "completion_tokens",
            "total_tokens",
            "api_requests",
            "gpu_hours",
            "cpu_unit_hours",
            "storage_gb_days",
        ],
        ZERO,
    )
    for f in facts:
        result[CATEGORIES[f["resource_category"]]] += f["amount"]
        result["total_cost"] += f["amount"]
        result["prompt_tokens"] += f["input_tokens"] + f["cached_tokens"]
        result["cached_tokens"] += f["cached_tokens"]
        result["completion_tokens"] += f["output_tokens"]
        result["api_requests"] += f["request_count"]
        if f["unit"] not in ("tokens", "requests"):
            result[
                {
                    "gpu_hours": "gpu_hours",
                    "unit_hours": "cpu_unit_hours",
                    "gib_days": "storage_gb_days",
                }[f["unit"]]
            ] += f["quantity"]
    result["compute_cost"] = result["gpu_instance_cost"] + result["cpu_instance_cost"]
    result["total_tokens"] = result["prompt_tokens"] + result["completion_tokens"]
    return result


async def _allocation_route_owners(session, route_ids):
    """批量读取计费用量关联路由的组织标识。"""
    if not route_ids:
        return {}
    rows = await session.exec(
        select(
            ModelRoute.id,
            ModelRoute.owner_principal_id,
            Principal.name,
            ModelRoute.name,
        )
        .outerjoin(Principal, Principal.id == ModelRoute.owner_principal_id)
        .where(ModelRoute.id.in_(route_ids))
    )
    return {
        route_id: (owner_id, name, route_name)
        for route_id, owner_id, name, route_name in rows
    }


async def allocation_route_target(
    session, model_name
) -> tuple[Optional[int], tuple[str, ...]]:
    """按推理服务的路由解析规则提取请求名、裸名和组织全名。"""
    from gpustack.server.services import ModelRouteService

    route = await ModelRouteService(session).get_by_name(model_name)
    if route is None and "/" not in model_name:
        # 网关可能转发已经改写为裸名的路由，只有唯一活跃名称可用于还原。
        matches = (
            await session.exec(
                select(ModelRoute)
                .where(
                    ModelRoute.name == model_name,
                    ModelRoute.deleted_at.is_(None),
                )
                .limit(2)
            )
        ).all()
        if len(matches) == 1:
            route = matches[0]
    if route is None or route.deleted_at is not None:
        return None, (model_name,)
    owners = await _allocation_route_owners(session, {route.id})
    return route.id, _route_keys(route.name, owners.get(route.id))


async def allocation_route_keys(session, model_name):
    """返回请求路由的分摊名称集合。"""
    _, keys = await allocation_route_target(session, model_name)
    return keys


def allocation_route_query(value, route_id=None):
    """按主键、组织限定名或裸名查询活跃路由。"""
    query = select(ModelRoute.id).where(ModelRoute.deleted_at.is_(None))
    if route_id is None and value.isascii() and value.isdecimal():
        route_id = int(value) if len(value) <= 10 else 0
    if route_id is not None:
        return query.where(
            ModelRoute.id == route_id if 0 < route_id <= 2**31 - 1 else literal(False)
        )
    if "/" not in value:
        return query.where(ModelRoute.name == value)
    owner, _, name = value.partition("/")
    return query.join(Principal, Principal.id == ModelRoute.owner_principal_id).where(
        ModelRoute.name == name,
        Principal.name == owner,
        Principal.kind == PrincipalType.ORG,
        Principal.deleted_at.is_(None),
        Principal.is_active,
    )


def _route_keys(bare_name, owner):
    """组织全名优先于裸名，避免不同别名的分摊比例被重复计算。"""
    canonical = (
        effective_route_name(bare_name, owner[1], owner[0] == platform_principal_id())
        if owner
        else bare_name
    )
    return tuple(dict.fromkeys(key for key in (canonical, bare_name) if key))


def _allocation_scope_match(rule, scope, fact, keys):
    """路由事实优先用稳定主键，其余事实沿用原有维度键。"""
    if scope != "model_route":
        return rule.scope_value in keys
    route_id = fact.get("model_route_id")
    if route_id is not None:
        return rule.model_route_id == route_id
    return rule.scope_value in keys


def _match_allocation_group(fact, rules):
    """按特异度与组织归属选择分摊规则组。"""
    org_id = fact.get("organization")
    for scope in ("api_key", "user", "model_route", "organization", "resource_type"):
        if scope == "model_route" and fact.get("resource_category") != "llm_token":
            continue
        keys = (
            fact.get("route_allocation_keys", ())
            if scope == "model_route"
            else (fact.get("resource_category" if scope == "resource_type" else scope),)
        )
        keys = tuple(str(key) for key in keys if key is not None)
        group = [
            rule
            for rule in rules
            if rule.scope_type == scope
            and rule.owner_principal_id in (None, org_id)
            and _allocation_scope_match(rule, scope, fact, keys)
        ]
        if group:
            return _preferred_allocation_group(fact, scope, keys, group, org_id)
    return []


def _preferred_allocation_group(fact, scope, keys, group, org_id):
    """本组织规则优先，历史名称匹配按规范名称排序。"""
    local = [r for r in group if org_id is not None and r.owner_principal_id == org_id]
    matched = local or group
    if scope != "model_route" or fact.get("model_route_id") is None:
        preferred = min((r.scope_value for r in matched), key=keys.index)
        matched = [r for r in matched if r.scope_value == preferred]
    if scope == "model_route" and fact.get("model_route_id") is None:
        distinct_routes = {
            r.model_route_id for r in matched if r.model_route_id is not None
        }
        if len(distinct_routes) > 1 or sum(r.allocation_percent for r in matched) > 100:
            logger.warning(
                "Ignoring ambiguous historical route allocations: %s",
                [r.id for r in matched],
            )
            return []
    return sorted(matched, key=lambda r: (-r.priority, r.id or 0))


async def shares(session, facts):
    """按特异度层次与组织覆盖规则计算项目分摊比例并严格守恒 100%。"""
    stmt = (
        select(BillingCostAllocation)
        .join(BillingProject, BillingProject.id == BillingCostAllocation.project_id)
        .where(BillingCostAllocation.enabled, BillingProject.status == "active")
    )
    rules = (await session.exec(stmt)).all()
    result = []
    for fact in facts:
        group = _match_allocation_group(fact, rules)
        remainder = Decimal(100)
        for rule in group:
            result.append((rule.project_id, fact, rule.allocation_percent))
            remainder -= rule.allocation_percent
        if remainder > 0:
            result.append((None, fact, remainder))
    return result


def csv_cell(value):
    """转义可疑 CSV 公式前缀（忽略前导空白及控制字符）以防范电子表格注入。"""
    if not isinstance(value, str):
        return value
    index = 0
    while index < len(value) and (value[index].isspace() or ord(value[index]) < 32):
        index += 1
    if value.startswith(("\t", "\r")) or value[index:].startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def csv_response(headers, rows):
    """构造带 UTF-8 BOM、行数上限校验与公式注入防护的流式 CSV 下载响应。"""
    bounded_rows = list(islice(rows, 100_001))
    if len(bounded_rows) > 100_000:
        raise HTTPException(422, "Export exceeds 100,000 rows; shorten the date range")

    def stream():
        yield "\ufeff"
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        for row in chain((headers,), bounded_rows):
            writer.writerow([csv_cell(c) for c in row])
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()

    return StreamingResponse(
        stream(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="billing.csv"'},
    )
