"""计费插件独立同步数据库迁移模块，不触碰核心 Alembic 版本状态。"""

import logging
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock

from sqlalchemy import create_engine, func, inspect, or_, select, text, update
from sqlalchemy.engine import make_url

from gpustack.billing.engine import (
    allocation_route_query,
    as_utc,
    is_pricing_boundary_aligned,
)
from gpustack.billing.schemas import (
    BILLING_METADATA,
    BillingBudgetAlert,
    BillingCostAllocation,
    BillingSchemaVersion,
    BillingSettings,
)
from gpustack.schemas.links import ModelRoutePrincipalLink
from gpustack.schemas.model_routes import AccessPolicyEnum, ModelRoute
from gpustack.utils.rollup_tz import resolve_rollup_tz

logger = logging.getLogger(__name__)

_sqlite_lock = Lock()
_LOCKS = {
    "postgresql": (
        "SELECT pg_advisory_lock(hashtext('gpustack_billing_migrate'))",
        "SELECT pg_advisory_unlock(hashtext('gpustack_billing_migrate'))",
    ),
    "mysql": (
        "SELECT GET_LOCK('gpustack_billing_migrate', 30)",
        "SELECT RELEASE_LOCK('gpustack_billing_migrate')",
    ),
}
_UPGRADE_COLUMNS = (
    ("billing_cost_allocations", "model_route_id", "INTEGER"),
    ("billing_budgets", "target_version", "INTEGER NOT NULL DEFAULT 1"),
    ("billing_budget_alerts", "budget_target_version", "INTEGER NOT NULL DEFAULT 0"),
    (
        "billing_budget_alerts",
        "scope_type",
        "VARCHAR(32) NOT NULL DEFAULT 'legacy_admin_only'",
    ),
    ("billing_budget_alerts", "scope_id", "INTEGER"),
    ("billing_invoices", "idempotency_fingerprint", "VARCHAR(64)"),
    ("billing_settings", "gateway_sync_required_gen", "INTEGER NOT NULL DEFAULT 0"),
    ("billing_settings", "gateway_sync_applied_gen", "INTEGER NOT NULL DEFAULT 0"),
    ("billing_settings", "gateway_activation_gate_gen", "INTEGER NOT NULL DEFAULT 0"),
    ("billing_settings", "config_version", "INTEGER NOT NULL DEFAULT 1"),
)
_ALERT_UQ_NAME = "uix_billing_budget_alert_once"
_ALERT_UQ_COLS = "budget_id, budget_target_version, period_key, threshold_percent"


@contextmanager
def _migration_lock(conn):
    """按数据库方言获取迁移互斥锁，防止多实例并发建表冲突。"""
    dialect = conn.dialect.name
    if dialect == "sqlite":
        with _sqlite_lock:
            yield
        return
    acquire, release = _LOCKS[dialect]
    result = conn.execute(text(acquire)).scalar()
    try:
        if dialect == "mysql" and result != 1:
            raise RuntimeError("Could not acquire billing migration lock")
        conn.commit()
        yield
    finally:
        if conn.in_transaction():
            conn.rollback()
        conn.execute(text(release))


def _seed(conn, instance, key):
    """幂等写入计费插件初始化种子行。"""
    table = instance.__table__
    if (
        conn.execute(select(key).where(key == getattr(instance, key.name))).first()
        is None
    ):
        conn.execute(table.insert().values(**instance.model_dump()))


def _parse_db_timestamp(value):
    """将数据库返回的原生时间或 ISO 时间文本解析为 UTC aware datetime。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return as_utc(value)
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return as_utc(parsed)


def _check_existing_pricing_boundaries(conn) -> None:
    """在执行 v1 升级前扫描启用的定价规则时间边界，发现未对齐边界立即报错中止。"""
    if not inspect(conn).has_table("billing_pricing_rules"):
        return
    rows = conn.execute(
        text(
            "SELECT id, resource_category, effective_from, effective_to, enabled "
            "FROM billing_pricing_rules "
            "WHERE effective_from IS NOT NULL OR effective_to IS NOT NULL "
            "ORDER BY id"
        )
    ).all()
    tz = resolve_rollup_tz()
    violations = []
    for rule_id, category, raw_from, raw_to, enabled in rows:
        if not bool(enabled):
            continue
        start_dt = _parse_db_timestamp(raw_from)
        end_dt = _parse_db_timestamp(raw_to)
        if not is_pricing_boundary_aligned(category, start_dt, tz) or not (
            is_pricing_boundary_aligned(category, end_dt, tz)
        ):
            violations.append(
                f"id={rule_id} ({category}, effective_from={start_dt}, "
                f"effective_to={end_dt})"
            )
    if violations:
        raise RuntimeError(
            "Billing migration aborted due to unaligned enabled pricing rules: "
            + "; ".join(violations)
        )


def _ensure_upgrade_columns(conn) -> None:
    """幂等补齐 v2 新增字段；历史告警统一标记为仅管理员可见以防越权泄露。"""
    inspector = inspect(conn)
    existing = {}
    for table_name, col_name, col_def in _UPGRADE_COLUMNS:
        if table_name not in existing:
            existing[table_name] = {
                col["name"] for col in inspector.get_columns(table_name)
            }
        if col_name in existing[table_name]:
            continue
        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"))
        existing[table_name].add(col_name)


def _alert_unique_needs_upgrade(conn) -> bool:
    """判断告警唯一约束是否仍为不含 budget_target_version 的 v1 定义。"""
    inspector = inspect(conn)
    candidates = [
        *inspector.get_unique_constraints("billing_budget_alerts"),
        *(
            idx
            for idx in inspector.get_indexes("billing_budget_alerts")
            if idx.get("unique")
        ),
    ]
    for entry in candidates:
        cols = set(entry.get("column_names") or ())
        if entry.get("name") == _ALERT_UQ_NAME or cols == {
            "budget_id",
            "period_key",
            "threshold_percent",
        }:
            return "budget_target_version" not in cols
    return False


def _rebuild_sqlite_alerts_table(conn) -> None:
    """在 SQLite 下重建告警表以迁移唯一约束并保留全部历史告警数据。"""
    tmp_name = "billing_budget_alerts__v1_tmp"
    conn.execute(text(f"DROP TABLE IF EXISTS {tmp_name}"))
    conn.execute(text(f"ALTER TABLE billing_budget_alerts RENAME TO {tmp_name}"))
    for idx in inspect(conn).get_indexes(tmp_name):
        name = idx.get("name")
        if name and not name.startswith("sqlite_autoindex_"):
            conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
    BillingBudgetAlert.__table__.create(conn)
    cols = ", ".join(c.name for c in BillingBudgetAlert.__table__.columns)
    conn.execute(
        text(
            f"INSERT INTO billing_budget_alerts ({cols}) "
            f"SELECT {cols} FROM {tmp_name}"
        )
    )
    conn.execute(text(f"DROP TABLE {tmp_name}"))


def _upgrade_alert_unique_constraint(conn) -> None:
    """按方言将告警唯一约束从 v1 三列升级为 v2 四列。"""
    if not _alert_unique_needs_upgrade(conn):
        return
    dialect = conn.dialect.name
    if dialect == "sqlite":
        _rebuild_sqlite_alerts_table(conn)
        return
    if dialect == "postgresql":
        conn.execute(
            text(
                f"ALTER TABLE billing_budget_alerts "
                f"DROP CONSTRAINT IF EXISTS {_ALERT_UQ_NAME}"
            )
        )
    else:
        conn.execute(
            text(f"ALTER TABLE billing_budget_alerts DROP INDEX {_ALERT_UQ_NAME}")
        )
    conn.execute(
        text(
            f"ALTER TABLE billing_budget_alerts "
            f"ADD CONSTRAINT {_ALERT_UQ_NAME} UNIQUE ({_ALERT_UQ_COLS})"
        )
    )


def _allocation_migration_visibility(query, owner, has_grants):
    """限制旧组织分摊记录只绑定其可见的路由。"""
    if owner is None:
        return query
    conditions = [
        ModelRoute.owner_principal_id == owner,
        ModelRoute.access_policy.in_(
            (AccessPolicyEnum.PUBLIC, AccessPolicyEnum.AUTHED)
        ),
    ]
    if has_grants:
        conditions.append(
            select(ModelRoutePrincipalLink.id)
            .where(
                ModelRoutePrincipalLink.route_id == ModelRoute.id,
                ModelRoutePrincipalLink.principal_id == owner,
                ModelRoutePrincipalLink.deleted_at.is_(None),
            )
            .exists()
        )
    return query.where(or_(*conditions))


def _check_bound_allocation_totals(conn, table):
    """防止旧别名合并到同一路由后分摊总额超过百分之百。"""
    conflicts = conn.execute(
        select(table.c.owner_principal_id, table.c.model_route_id)
        .where(
            table.c.scope_type == "model_route",
            table.c.enabled,
            table.c.model_route_id.is_not(None),
        )
        .group_by(table.c.owner_principal_id, table.c.model_route_id)
        .having(func.sum(table.c.allocation_percent) > 100)
    ).all()
    if conflicts:
        raise RuntimeError(
            f"Route allocations exceed 100% for (owner ID, route ID): {conflicts}"
        )


def _backfill_allocation_route_ids(conn):
    """仅为能唯一解析到活跃路由的历史规则回填路由主键。"""
    if not inspect(conn).has_table("model_routes"):
        return
    table = BillingCostAllocation.__table__
    has_grants = inspect(conn).has_table(ModelRoutePrincipalLink.__tablename__)
    rules = conn.execute(
        select(
            table.c.id, table.c.scope_value, table.c.owner_principal_id, table.c.enabled
        ).where(table.c.scope_type == "model_route", table.c.model_route_id.is_(None))
    ).all()
    ambiguous = []
    for rule in rules:
        query = _allocation_migration_visibility(
            allocation_route_query(rule.scope_value),
            rule.owner_principal_id,
            has_grants,
        ).order_by(ModelRoute.id)
        matches = conn.execute(query).scalars().all()
        if len(matches) == 1:
            conn.execute(
                update(table)
                .where(table.c.id == rule.id)
                .values(model_route_id=matches[0])
            )

        elif len(matches) > 1 and rule.enabled:
            ambiguous.append((rule.id, rule.scope_value, list(matches)))
        elif rule.enabled:
            logger.warning(
                "No active model route for enabled billing allocation id=%s scope_value=%r "
                "owner_principal_id=%s",
                rule.id,
                rule.scope_value,
                rule.owner_principal_id,
            )
    if ambiguous:
        raise RuntimeError(
            "Billing migration aborted due to ambiguous enabled model_route allocations: "
            f"{ambiguous}"
        )
    _check_bound_allocation_totals(conn, table)


def run_billing_migrations(database_url: str) -> None:
    """使用同步连接在锁保护下幂等创建或升级计费表、索引与默认配置行。"""
    if not database_url:
        return
    url = make_url(database_url)
    drivers = {
        "postgresql+asyncpg": "postgresql",
        "mysql+asyncmy": "mysql+pymysql",
        "mysql": "mysql+pymysql",
        "sqlite+aiosqlite": "sqlite",
    }
    engine = create_engine(
        url.set(drivername=drivers.get(url.drivername, url.drivername))
    )
    try:
        with engine.connect() as conn, _migration_lock(conn), conn.begin():
            _check_existing_pricing_boundaries(conn)
            BILLING_METADATA.create_all(conn, checkfirst=True)
            _ensure_upgrade_columns(conn)
            _upgrade_alert_unique_constraint(conn)
            for table in BILLING_METADATA.tables.values():
                for index in table.indexes:
                    index.create(conn, checkfirst=True)
            versions = BillingSchemaVersion.__table__
            if (
                conn.execute(
                    select(versions.c.version).where(versions.c.version == "5")
                ).scalar_one_or_none()
                is None
            ):
                _backfill_allocation_route_ids(conn)
            _seed(conn, BillingSettings(), BillingSettings.__table__.c.id)
            _seed(
                conn,
                BillingSchemaVersion(version="5"),
                BillingSchemaVersion.__table__.c.version,
            )
    finally:
        engine.dispose()
