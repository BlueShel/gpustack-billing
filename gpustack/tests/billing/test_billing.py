"""企业级计费插件核心功能、隔离迁移、多租户权限与预算拦截单元测试。"""

import asyncio
import csv
import io
import socket
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from sqlalchemy import create_engine, delete, event, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack import envs
from gpustack.api.auth import (
    GATEWAY_AUTH_TOKEN_HEADER,
    GATEWAY_DOWNSTREAM_CONN_HEADER,
    SESSION_COOKIE_NAME,
    get_current_user,
)
from gpustack.api.exceptions import (
    ForbiddenException,
    ServiceUnavailableException,
    UnauthorizedException,
    register_handlers,
)
from gpustack.api import tenant
from gpustack.api.tenant import TenantContext, get_tenant_context
from gpustack.billing import budgets, routes
from gpustack.billing.budgets import guard
from gpustack.billing.plugin import BillingPlugin
from gpustack.billing.schemas import (
    BILLING_METADATA,
    BillingBudget,
    BillingBudgetAlert,
    BillingCostAllocation,
    BillingInvoice,
    BillingPricingRule,
    BillingProject,
    BillingRequestOrgGrant,
    BillingSettings,
    Report,
    utc_now,
)
from gpustack.extension import PluginContext
from gpustack.routes import token
from gpustack.schemas.api_keys import ApiKey, PermissionScope
from gpustack.schemas.links import ModelRoutePrincipalLink
from gpustack.schemas.metered_usage import MeteredUsage, MeteredUsageArchive
from gpustack.schemas.model_routes import AccessPolicyEnum, ModelRoute
from gpustack.schemas.model_usage import ModelUsage, OperationEnum
from gpustack.schemas.model_usage_details import (
    ModelUsageDetails,
    ModelUsageDetailsArchive,
)
from gpustack.schemas.principals import (
    OrgRole,
    Principal,
    PrincipalMembership,
    PrincipalType,
)
from gpustack.security import AUTH_CACHE_HEADER, JWTManager
from gpustack.server.deps import get_session

ORG = 10
OTHER_ORG = 20
MEMBER = 1
OWNER = 2
ADMIN = 3
DAY = date(2026, 12, 9)
BILLING = "/v2/billing"
CORE_TABLES = (
    Principal,
    PrincipalMembership,
    ApiKey,
    ModelRoute,
    ModelRoutePrincipalLink,
    ModelUsage,
    ModelUsageDetails,
    ModelUsageDetailsArchive,
    MeteredUsage,
    MeteredUsageArchive,
)
TABLES = {
    "billing_schema_versions",
    "billing_settings",
    "billing_pricing_rules",
    "billing_projects",
    "billing_cost_allocations",
    "billing_budgets",
    "billing_budget_alerts",
    "billing_request_org_grants",
    "billing_invoices",
    "billing_invoice_items",
}


def _plugin_context(app, url):
    """构造用于单测的计费插件上下文对象。"""
    cfg = SimpleNamespace(database_url=url, get_database_url=lambda: url)
    return PluginContext(name="billing", plugin_cls=BillingPlugin, app=app, cfg=cfg)


def test_billing_migration_is_idempotent_and_isolated(tmp_path):
    """验证计费表独立迁移具备幂等性且不污染核心元数据与 alembic_version。"""
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("CREATE TABLE alembic_version (version_num VARCHAR(32))")
            )
            connection.execute(
                text("INSERT INTO alembic_version VALUES ('c8d3e6f1a902')")
            )

        ctx = _plugin_context(
            FastAPI(), url.replace("sqlite://", "sqlite+aiosqlite://")
        )
        BillingPlugin.migrate(ctx)
        BillingPlugin.migrate(ctx)

        assert set(BILLING_METADATA.tables) == TABLES
        assert TABLES.isdisjoint(SQLModel.metadata.tables)
        assert set(inspect(engine).get_table_names()) == TABLES | {"alembic_version"}
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == "c8d3e6f1a902"
            )
            assert (
                connection.execute(
                    text("SELECT version FROM billing_schema_versions")
                ).scalar_one()
                == "5"
            )
            settings = connection.execute(
                text(
                    "SELECT id, currency, currency_symbol, token_unit_size "
                    "FROM billing_settings"
                )
            ).one()
            assert tuple(settings) == (1, "CNY", "¥", 1_000_000)
        for table in BILLING_METADATA.tables.values():
            assert all(
                key.column.table.metadata is BILLING_METADATA
                for key in table.foreign_keys
            )
    finally:
        engine.dispose()


@pytest_asyncio.fixture
async def billing(tmp_path, monkeypatch):
    """构建带内存 SQLite、多角色测试主体及计费路由的异步测试夹具。"""
    monkeypatch.setattr(envs, "TIMEZONE", "UTC")
    monkeypatch.delenv("GPUSTACK_BILLING_ALLOW_PRIVATE_WEBHOOKS", raising=False)
    from collections import OrderedDict
    from gpustack.billing import org_grants

    monkeypatch.setattr(org_grants, "_request_grants", OrderedDict())
    guard.invalidate()
    from gpustack.server import gateway_auth_reconciler

    monkeypatch.setattr(gateway_auth_reconciler, "get_global_config", lambda: None)
    url = f"sqlite+aiosqlite:///{tmp_path / 'billing.db'}"
    engine = create_async_engine(url)
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    app = FastAPI()
    register_handlers(app)
    monkeypatch.setattr(gateway_auth_reconciler, "_billing_permanent_gate", False)
    BillingPlugin.setup(_plugin_context(app, url))

    async def seed(*rows):
        async with session_factory() as session:
            session.add_all(rows)
            await session.commit()

    contexts = {
        "admin": TenantContext(
            Principal(id=ADMIN, name="admin", is_admin=True), True, None, None
        ),
        "admin-org": TenantContext(
            Principal(id=ADMIN, name="admin", is_admin=True), True, ORG, None
        ),
        "owner": TenantContext(
            Principal(id=OWNER, name="owner"), False, ORG, OrgRole.OWNER
        ),
        "other-owner": TenantContext(
            Principal(id=OWNER, name="owner"), False, OTHER_ORG, OrgRole.OWNER
        ),
        "member": TenantContext(
            Principal(id=MEMBER, name="member"), False, ORG, OrgRole.MEMBER
        ),
        "inference-key": TenantContext(
            Principal(id=MEMBER, name="member"), False, ORG, OrgRole.MEMBER
        ),
        "personal": TenantContext(
            Principal(id=MEMBER, name="member"),
            False,
            MEMBER,
            OrgRole.OWNER,
            current_is_personal_scope=True,
        ),
        "system": TenantContext(
            Principal(id=4, name="system", kind=PrincipalType.SYSTEM), True, None, None
        ),
    }

    async def get_test_user(request: Request):
        actor = request.headers["x-test-actor"]
        if actor == "anonymous":
            raise UnauthorizedException(message="Authentication required")
        if actor == "inference-key":
            request.state.api_key = SimpleNamespace(scope=[PermissionScope.INFERENCE])
        return contexts[actor].user

    async def get_test_tenant(request: Request):
        return contexts[request.headers["x-test-actor"]]

    async def get_test_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides.update(
        {
            get_session: get_test_session,
            get_current_user: get_test_user,
            get_tenant_context: get_test_tenant,
        }
    )

    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda conn: SQLModel.metadata.create_all(
                    conn, tables=[model.__table__ for model in CORE_TABLES]
                )
            )
            await connection.run_sync(BILLING_METADATA.create_all)
        await seed(
            BillingSettings(default_input_price_per_1m=Decimal("10")),
            Principal(id=ORG, name="org", kind=PrincipalType.ORG),
            Principal(id=OTHER_ORG, name="other-org", kind=PrincipalType.ORG),
            contexts["member"].user,
            contexts["owner"].user,
            contexts["admin"].user,
        )
        await seed(
            PrincipalMembership(
                parent_principal_id=ORG, member_principal_id=MEMBER, role=OrgRole.MEMBER
            ),
            PrincipalMembership(
                parent_principal_id=ORG, member_principal_id=OWNER, role=OrgRole.OWNER
            ),
            PrincipalMembership(
                parent_principal_id=OTHER_ORG,
                member_principal_id=OWNER,
                role=OrgRole.OWNER,
            ),
            ApiKey(
                id=100,
                name="org-key",
                access_key="test-access",
                hashed_secret_key="test-hash",
                user_id=MEMBER,
                owner_principal_id=ORG,
            ),
            ApiKey(
                id=200,
                name="other-key",
                access_key="other-access",
                hashed_secret_key="other-hash",
                user_id=OWNER,
                owner_principal_id=OTHER_ORG,
            ),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def request(method, path, *, actor="admin", expected=200, **kwargs):
                response = await client.request(
                    method, BILLING + path, headers={"x-test-actor": actor}, **kwargs
                )
                statuses = (expected,) if isinstance(expected, int) else expected
                assert response.status_code in statuses, response.text
                return response

            yield SimpleNamespace(
                app=app,
                request=request,
                seed=seed,
                session=session_factory,
                contexts=contexts,
            )
    finally:
        guard.invalidate()
        await engine.dispose()


def _report(**fields):
    return {
        "start_date": DAY.isoformat(),
        "end_date": DAY.isoformat(),
        "scope": "all",
        **fields,
    }


def _usage(model_name, **fields):
    return ModelUsage(
        **{
            "model_name": model_name,
            "user_id": MEMBER,
            "consumer_principal_id": ORG,
            "owner_principal_id": OTHER_ORG,
            "date": DAY,
            "prompt_token_count": 1_000_000,
            "completion_token_count": 0,
            "request_count": 1,
            "operation": OperationEnum.CHAT_COMPLETION,
            **fields,
        }
    )


def _rule(name, match_key="*", **fields):
    return BillingPricingRule(
        name=name, resource_category="llm_token", match_key=match_key, **fields
    )


@pytest.mark.asyncio
async def test_billing_router_requires_human_management_scope(billing):
    """验证计费接口要求人类管理作用域，并限制全局配置的写权限及只读字段。"""
    for actor, status in (("anonymous", 401), ("system", 403), ("inference-key", 403)):
        await billing.request("GET", "/settings", actor=actor, expected=status)
    response = await billing.request("GET", "/settings", actor="member")
    assert response.json()["capabilities"]["can_manage_settings"] is False
    assert response.json()["token_unit_size"] == 1_000_000
    await billing.request(
        "PUT", "/settings", actor="owner", expected=403, json={"currency": "USD"}
    )
    await billing.request(
        "PUT", "/settings", expected=(400, 422), json={"token_unit_size": 1}
    )
    response = await billing.request("PUT", "/settings", json={"currency": "USD"})
    assert response.json()["currency_symbol"] == "$"
    assert response.json()["capabilities"]["can_manage_settings"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actor", "scope", "models"),
    [
        (
            "admin",
            "all",
            {"org-self", "org-peer", "foreign", "personal", "legacy", "admin"},
        ),
        ("admin", "self", {"admin"}),
        ("admin-org", "all", {"org-self", "org-peer"}),
        ("admin-org", "self", set()),
        ("owner", "all", {"org-self", "org-peer"}),
        ("owner", "self", {"org-peer"}),
        ("member", "all", {"org-self"}),
        ("personal", "all", {"personal", "legacy"}),
    ],
)
async def test_reports_apply_consumer_and_actor_scope(billing, actor, scope, models):
    """验证报表汇总、明细与导出严格遵守四态消费作用域隔离规则。"""
    await billing.seed(
        _usage("org-self"),
        _usage("org-peer", user_id=OWNER),
        _usage("foreign", owner_principal_id=ORG, consumer_principal_id=OTHER_ORG),
        _usage("personal", consumer_principal_id=MEMBER),
        _usage("legacy", consumer_principal_id=None),
        _usage("admin", consumer_principal_id=None, user_id=ADMIN),
    )
    body = _report(scope=scope)
    response = await billing.request("POST", "/summary", actor=actor, json=body)
    summary = response.json()
    assert summary["total_cost"] == 10 * len(models)
    assert set(summary["filter_options"]["models"]) == models

    response = await billing.request(
        "POST", "/breakdown/export", actor=actor, json=body
    )
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert {row["name"] for row in rows} == models

    response = await billing.request(
        "POST",
        "/breakdown",
        actor=actor,
        json=_report(scope=scope, filters={"organization_ids": [OTHER_ORG]}),
    )
    expected = {"foreign"} if actor == "admin" and scope == "all" else set()
    assert {row["name"] for row in response.json()["items"]} == expected


@pytest.mark.asyncio
async def test_token_pricing_specificity_tie_break_and_cached_input_clamp(billing):
    """验证 Token 定价按特异度与优先级匹配、汇率换算及缓存 Token 上限限幅。"""
    start = datetime(2026, 12, 9, tzinfo=timezone.utc)
    await billing.seed(
        _usage(
            "chat",
            model_route_id=11,
            prompt_cached_token_count=400_000,
            completion_token_count=200_000,
        ),
        _usage(
            "clamped",
            model_route_id=11,
            prompt_cached_token_count=2_000_000,
            completion_token_count=-10_000,
        ),
        _rule(
            "wildcard",
            operation="chat_completion",
            priority=999,
            input_price_per_1m=Decimal("999"),
        ),
        _rule(
            "route-default",
            model_route_id=11,
            priority=999,
            input_price_per_1m=Decimal("999"),
        ),
        _rule(
            "exact-operation",
            "chat",
            operation="chat_completion",
            priority=999,
            input_price_per_1m=Decimal("999"),
        ),
        _rule(
            "older",
            model_route_id=11,
            operation="chat_completion",
            input_price_per_1m=Decimal("999"),
        ),
        _rule(
            "winner",
            model_route_id=11,
            operation="chat_completion",
            effective_from=start,
            currency="USD",
            input_price_per_1m=Decimal("2"),
            cached_input_price_per_1m=Decimal("1"),
            output_price_per_1m=Decimal("5"),
        ),
        _rule(
            "expired",
            model_route_id=11,
            operation="chat_completion",
            priority=999,
            effective_to=start,
            input_price_per_1m=Decimal("999"),
        ),
        _rule(
            "disabled",
            model_route_id=11,
            operation="chat_completion",
            priority=999,
            enabled=False,
            input_price_per_1m=Decimal("999"),
        ),
    )
    response = await billing.request("POST", "/summary", json=_report())
    body = response.json()
    assert body["token_cost"] == 25.92
    assert body["total_tokens"] == 2_200_000
    assert body["cached_tokens"] == 1_400_000

    response = await billing.request("GET", "/pricing-rules")
    winner = next(item for item in response.json()["items"] if item["name"] == "winner")
    assert winner["input_price_per_1m"] == 2
    assert winner["input_price_per_1m_str"] == "2.00000000"


@pytest.mark.asyncio
async def test_completed_request_billing_uses_live_and_archived_details(
    billing, monkeypatch, caplog
):
    """验证按次计费联合实时与归档明细表且仅统计 completed=True 的请求。"""
    monkeypatch.setattr(envs, "TIMEZONE", "Asia/Shanghai")
    included = datetime(2026, 12, 8, 16, tzinfo=timezone.utc)
    excluded = datetime(2026, 12, 9, 16, tzinfo=timezone.utc)
    dimensions = dict(
        model_name="image",
        user_id=MEMBER,
        consumer_principal_id=ORG,
        operation=OperationEnum.IMAGE_GENERATION,
        prompt_token_count=0,
        completion_token_count=0,
        date=DAY,
    )
    await billing.seed(
        _rule(
            "image",
            "image",
            operation="image_generation",
            per_request_price=Decimal("2.5"),
        ),
        _usage(
            "image",
            operation=OperationEnum.IMAGE_GENERATION,
            prompt_token_count=0,
            request_count=10,
        ),
        ModelUsageDetails(id=1, completed=True, completed_at=included, **dimensions),
        ModelUsageDetailsArchive(
            id=2, completed=True, completed_at=included, **dimensions
        ),
        ModelUsageDetails(id=2, completed=False, completed_at=included, **dimensions),
        ModelUsageDetailsArchive(
            id=3, completed=False, completed_at=included, **dimensions
        ),
        ModelUsageDetails(id=3, completed=True, completed_at=included, **dimensions),
        ModelUsageDetails(id=4, completed=True, completed_at=excluded, **dimensions),
    )
    response = await billing.request("POST", "/summary", actor="owner", json=_report())
    body = response.json()
    assert body["api_requests"] == 2
    assert body["token_cost"] == 5
    assert "2 conflicting archived IDs in model_usage_details" in caplog.text


def _meter(model, index, resource_type, bucket_start, quantity, sku_count=1):
    storage = resource_type == "persistent_volume"
    return model(
        id=index,
        resource_id=index,
        resource_name=resource_type,
        resource_type=resource_type,
        meter_key="storage.capacity" if storage else "instance.uptime",
        unit="mib_seconds" if storage else "seconds",
        bucket_start=bucket_start,
        quantity=quantity,
        sku_count=Decimal(sku_count),
        creator_id=MEMBER,
        owner_principal_id=OTHER_ORG,
        consumer_principal_id=ORG,
    )


@pytest.mark.asyncio
async def test_metered_conversion_archives_and_local_day_boundaries(
    billing, monkeypatch
):
    """验证算力与存储计量单位换算、归档表联合以及本地汇总时区日边界切分。"""
    monkeypatch.setattr(envs, "TIMEZONE", "Asia/Shanghai")
    start = datetime(2026, 12, 8, 16, tzinfo=timezone.utc)
    end = datetime(2026, 12, 9, 16, tzinfo=timezone.utc)
    prices = {"gpu_instance": 8, "cpu_instance": 3, "persistent_volume": 2}
    await billing.seed(
        *(
            BillingPricingRule(
                name=category,
                resource_category=category,
                match_key="*",
                unit_price=Decimal(price),
            )
            for category, price in prices.items()
        ),
        _meter(MeteredUsageArchive, 1, "gpu_instance", start, 3_600, "0.5"),
        _meter(MeteredUsage, 1, "gpu_instance", start, 7_200, "0.5"),
        _meter(MeteredUsageArchive, 2, "cpu_instance", start, 3_600, 2),
        _meter(MeteredUsageArchive, 3, "persistent_volume", start, 2_048 * 86_400),
        _meter(MeteredUsage, 4, "gpu_instance", end, 3_600, 10),
    )
    response = await billing.request("POST", "/summary", actor="owner", json=_report())
    body = response.json()
    assert body["gpu_hours"] == 0.5
    assert body["cpu_unit_hours"] == 2
    assert body["storage_gb_days"] == 2
    assert body["total_cost"] == 14
    assert [(item["date"], item["total_cost"]) for item in body["series"]] == [
        (DAY.isoformat(), 14)
    ]


def _allocation(project_id, scope_type="api_key", scope_value="100", percent="60"):
    return dict(
        name=f"rule-{project_id}-{scope_type}",
        project_id=project_id,
        scope_type=scope_type,
        scope_value=scope_value,
        allocation_percent=percent,
    )


@pytest.mark.asyncio
async def test_allocation_serializes_writes_and_uses_most_specific_group(billing):
    """验证并发分摊写入串行校验百分比上限，并按最特异匹配组进行成本分摊。"""
    await billing.seed(
        BillingProject(id=1, code="a", name="A", owner_principal_id=ORG),
        BillingProject(id=2, code="b", name="B", owner_principal_id=ORG),
        BillingProject(
            id=3, code="foreign", name="Foreign", owner_principal_id=OTHER_ORG
        ),
        _usage("shared", api_key_id=100),
    )
    await billing.request(
        "POST",
        "/allocations",
        actor="owner",
        expected=(403, 404),
        json=_allocation(3),
    )
    await billing.request(
        "POST",
        "/allocations",
        actor="owner",
        expected=(400, 403, 404, 422),
        json=_allocation(1, scope_value="200"),
    )
    await billing.request(
        "POST",
        "/allocations",
        actor="member",
        expected=403,
        json=_allocation(1),
    )
    replies = await asyncio.gather(
        *(
            billing.request(
                "POST",
                "/allocations",
                actor="owner",
                expected=(200, 201, 400, 422),
                json=_allocation(project_id),
            )
            for project_id in (1, 2)
        )
    )
    assert sum(r.is_success for r in replies) == 1
    winning_project = next(r.json()["project_id"] for r in replies if r.is_success)
    await billing.request(
        "POST",
        "/allocations",
        actor="owner",
        expected=(200, 201),
        json=_allocation(3 - winning_project, "organization", str(ORG), "100"),
    )
    result = (
        await billing.request("POST", "/chargeback", actor="owner", json=_report())
    ).json()
    assert result["total_cost"] == 10
    assert result["allocated_cost"] == 6
    assert result["unallocated_cost"] == 4
    assert [
        (item["project_id"], item["allocated_cost"]) for item in result["items"]
    ] == [(winning_project, 6)]


@pytest.mark.asyncio
async def test_platform_admin_in_org_cannot_manage_foreign_records(billing):
    """验证切入组织上下文的平台管理员不能读写其他组织的计费配置记录。"""
    await billing.seed(
        BillingProject(id=1, code="local", name="Local", owner_principal_id=ORG),
        BillingProject(
            id=2, code="foreign", name="Foreign", owner_principal_id=OTHER_ORG
        ),
    )
    rows = (await billing.request("GET", "/projects", actor="admin-org")).json()[
        "items"
    ]
    assert [row["id"] for row in rows] == [1]
    await billing.request(
        "PUT",
        "/projects/2",
        actor="admin-org",
        expected=(403, 404),
        json={"name": "Blocked"},
    )
    await billing.request(
        "DELETE", "/projects/2", actor="admin-org", expected=(403, 404)
    )


def _budget(**fields):
    return {
        "name": "Test budget",
        "scope_type": "organization",
        "scope_id": ORG,
        "owner_principal_id": ORG,
        "limit_amount": "10",
        "period_type": "total",
        "alert_thresholds": [100],
        **fields,
    }


@pytest.mark.asyncio
async def test_budget_evaluation_deduplicates_alerts_and_limits_org_visibility(
    billing, monkeypatch
):
    """验证预算评估在同周期同阈值下幂等去重，并对普通成员脱敏告警信息。"""
    today = datetime.now(timezone.utc).date()
    monkeypatch.setattr(budgets, "notify", AsyncMock())
    await billing.seed(
        _usage("local", date=today),
        _usage("foreign", date=today, consumer_principal_id=OTHER_ORG),
        BillingBudget(**_budget(id=1)),
        BillingBudget(
            **_budget(id=2, scope_id=OTHER_ORG, owner_principal_id=OTHER_ORG)
        ),
        BillingBudget(
            **_budget(
                id=3,
                scope_type="user",
                scope_id=MEMBER,
                webhook_url="https://hooks.example.test/?token=private",
            )
        ),
    )
    await billing.request("POST", "/budgets/evaluate", actor="member", expected=403)
    for _ in range(2):
        await billing.request("POST", "/budgets/evaluate", actor="owner")
    async with billing.session() as session:
        alerts = (
            await session.exec(
                select(BillingBudgetAlert).order_by(BillingBudgetAlert.budget_id)
            )
        ).all()
        assert [(a.budget_id, a.period_key, a.threshold_percent) for a in alerts] == [
            (1, "total", 100),
            (3, "total", 100),
        ]
        org_alert_id, personal_alert_id = [a.id for a in alerts]
        alerts[-1].webhook_error = "historical private webhook error"
        await session.commit()

    mine = (await billing.request("GET", "/budgets", actor="member")).json()["items"]
    assert [row["id"] for row in mine] == [3]
    assert not mine[0].get("webhook_url")
    mine = (await billing.request("GET", "/alerts", actor="member")).json()["items"]
    assert [row["id"] for row in mine] == [personal_alert_id]
    assert all(not row.get("webhook_error") for row in mine)
    await billing.request(
        "POST",
        f"/alerts/{org_alert_id}/acknowledge",
        actor="member",
        expected=(403, 404),
    )
    result = await billing.request(
        "POST", f"/alerts/{org_alert_id}/acknowledge", actor="owner"
    )
    assert result.json()["status"] == "acknowledged"
    await billing.request("POST", "/budgets/evaluate", actor="admin-org")
    foreign = (await billing.request("GET", "/alerts", actor="other-owner")).json()[
        "items"
    ]
    assert foreign == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://8.8.8.8/hook",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/hook",
        "https://[::ffff:127.0.0.1]/hook",
        "https://account:password@8.8.8.8/hook",
    ],
)
async def test_webhook_rejects_insecure_schemes_credentials_and_non_public_ips(
    billing, url
):
    """验证预算 Webhook 配置拒绝非 HTTPS、含凭据及私网/回环/元数据地址。"""
    await billing.request(
        "POST",
        "/budgets",
        actor="owner",
        expected=(400, 422),
        json=_budget(webhook_url=url),
    )


def _invoice(**fields):
    return {
        "period_start": DAY.isoformat(),
        "period_end": DAY.isoformat(),
        "scope_type": "organization",
        "scope_id": ORG,
        **fields,
    }


@pytest.mark.asyncio
async def test_invoice_freezes_costs_and_applies_permissions_and_status_transitions(
    billing,
):
    """验证账单不可变价格快照、幂等重试、HTML CSP 导出与状态流转刷新结果。"""
    note = '<img src=x onerror="alert(1)">'
    await billing.seed(
        _usage("local"),
        _usage("peer", user_id=OWNER),
        _usage("foreign", consumer_principal_id=OTHER_ORG),
    )
    for payload in (
        _invoice(scope_type="platform", scope_id=None),
        _invoice(scope_id=None),
        _invoice(scope_id=OTHER_ORG),
        _invoice(scope_type="user", scope_id=ADMIN),
    ):
        await billing.request(
            "POST", "/invoices/generate", actor="owner", expected=403, json=payload
        )
    payload = _invoice(tax_rate="0.075", notes=note, idempotency_key="monthly-org-10")
    response = await billing.request(
        "POST", "/invoices/generate", actor="owner", expected=(200, 201), json=payload
    )
    invoice = response.json()
    invoice_id = invoice["id"]
    path = f"/invoices/{invoice_id}"
    assert invoice["subtotal_amount"] == 20
    assert invoice["tax_amount"] == 1.5
    assert invoice["total_amount_str"] == "21.50000000"
    assert {row["item_name"] for row in invoice["items"]} == {"local", "peer"}
    assert sum(Decimal(row["amount_str"]) for row in invoice["items"]) == Decimal("20")
    await billing.request(
        "PUT", "/settings", json={"default_input_price_per_1m": "100"}
    )
    response = await billing.request(
        "POST", "/invoices/generate", actor="owner", expected=(200, 201), json=payload
    )
    assert response.json()["id"] == invoice_id
    assert response.json()["total_amount_str"] == "21.50000000"
    for actor in ("member", "other-owner"):
        await billing.request("GET", path, actor=actor, expected=(403, 404))
        await billing.request("GET", path + "/export", actor=actor, expected=(403, 404))

    html = await billing.request(
        "GET", path + "/export", actor="owner", params={"format": "html"}
    )
    assert "default-src 'none'" in html.headers["content-security-policy"]
    assert note not in html.text
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html.text

    await billing.request(
        "PATCH",
        path + "/status",
        actor="owner",
        expected=(400, 409, 422),
        json={"status": "paid"},
    )
    response = await billing.request(
        "PATCH", path + "/status", actor="owner", json={"status": "issued"}
    )
    issued = response.json()
    assert issued["status"] == "issued"
    assert issued["issued_at"] is not None
    assert issued["paid_at"] is None
    await billing.request("DELETE", path, actor="owner", expected=(400, 409, 422))
    response = await billing.request(
        "PATCH", path + "/status", actor="owner", json={"status": "paid"}
    )
    paid = response.json()
    assert paid["status"] == "paid"
    assert paid["issued_at"] == issued["issued_at"]
    assert paid["paid_at"] is not None


@pytest.mark.asyncio
async def test_org_member_can_only_read_and_export_own_personal_invoice(billing):
    """验证普通成员仅能读取与导出本人个人账单，且禁止生成或变更账单状态。"""
    await billing.seed(
        _usage("matching"),
        _usage("other-org", consumer_principal_id=OTHER_ORG),
        _usage("other-member", user_id=OWNER),
    )
    payload = _invoice(scope_type="user", scope_id=MEMBER)
    response = await billing.request(
        "POST", "/invoices/generate", actor="owner", expected=(200, 201), json=payload
    )
    invoice_id = response.json()["id"]
    path = f"/invoices/{invoice_id}"
    result = (await billing.request("GET", path, actor="member")).json()
    assert result["subtotal_amount"] == 10
    response = await billing.request("GET", path + "/export", actor="member")
    assert response.content.startswith(b"\xef\xbb\xbf")
    await billing.request("GET", path, actor="other-owner", expected=(403, 404))
    await billing.request(
        "PATCH",
        path + "/status",
        actor="member",
        expected=403,
        json={"status": "issued"},
    )
    await billing.request(
        "POST", "/invoices/generate", actor="member", expected=403, json=payload
    )


@pytest.mark.asyncio
async def test_csv_export_ignores_pagination_and_neutralizes_formulas(billing):
    """验证 CSV 导出忽略分页参数并转义含前导空白的控制字符公式前缀。"""
    await billing.seed(_usage("  \t=1+1"), _usage("word"))
    response = await billing.request(
        "POST",
        "/breakdown/export",
        actor="owner",
        json=_report(perPage=1, page=2),
    )
    assert response.headers["content-type"].startswith("text/csv")
    assert response.content.startswith(b"\xef\xbb\xbf")
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert len(rows) == 2
    malicious = next(row["name"] for row in rows if "=1+1" in row["name"])
    assert malicious.startswith("'")


@pytest.mark.asyncio
async def test_webhook_revalidates_dns_at_send_time_and_redacts_failure(
    billing, monkeypatch
):
    """验证发送 Webhook 前实时复检 DNS 解析拦截内网回落，并对错误原因脱敏。"""
    today = datetime.now(timezone.utc).date()
    await billing.seed(_usage("local", date=today))
    url = "https://hooks.example.test/billing?token=private-token"
    address_type = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
    public = [(*address_type, ("8.8.8.8", 443))]
    private = [(*address_type, ("127.0.0.1", 443))]
    lookup = AsyncMock(side_effect=[public, public + private])
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)

    def unexpected_client(*args, **kwargs):
        pytest.fail("DNS 校验失败时不能建立 Webhook 客户端连接")

    monkeypatch.setattr(httpx, "AsyncClient", unexpected_client)
    await billing.request(
        "POST",
        "/budgets",
        actor="owner",
        expected=(200, 201),
        json=_budget(webhook_url=url),
    )
    await billing.request("POST", "/budgets/evaluate", actor="owner")
    rows = (await billing.request("GET", "/alerts", actor="owner")).json()["items"]
    assert len(rows) == 1
    alert = rows[0]
    assert lookup.await_count == 2
    assert alert["webhook_status"] == "failed"
    assert "private-token" not in (alert["webhook_error"] or "")
    assert "hooks.example.test" not in (alert["webhook_error"] or "")


@pytest.mark.asyncio
async def test_project_budget_guard_matches_consumer_and_reloads_after_update(billing):
    """验证项目硬预算按消费归属准确拦截请求、新建异常并在更新后失效缓存。"""
    today = datetime.now(timezone.utc).date()
    await billing.seed(
        _usage("limited", date=today, api_key_id=100),
        BillingProject(id=1, code="limited", name="Limited", owner_principal_id=ORG),
        BillingCostAllocation(
            name="limited model",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="limited",
            allocation_percent=Decimal("100"),
        ),
    )
    request = SimpleNamespace(
        state=SimpleNamespace(user=billing.contexts["member"].user),
        headers={},
    )
    budget = _budget(scope_type="project", scope_id=1, hard_limit_enabled=True)
    async with billing.session() as session:
        assert (
            await guard.enforce_resource_request(
                session, request, model_name="limited", owner_principal_id=ORG
            )
            is None
        )
    response = await billing.request(
        "POST", "/budgets", actor="owner", expected=(200, 201), json=budget
    )
    budget_id = response.json()["id"]

    async with billing.session() as session:
        errors = []
        for _ in range(2):
            with pytest.raises(ForbiddenException) as error:
                await guard.enforce_resource_request(
                    session, request, model_name="limited", owner_principal_id=ORG
                )
            errors.append(error.value)
        assert errors[0] is not errors[1]
        assert (
            await guard.enforce_resource_request(
                session, request, model_name="unlimited", owner_principal_id=ORG
            )
            is None
        )
        assert (
            await guard.enforce_resource_request(
                session, request, model_name="limited", owner_principal_id=OTHER_ORG
            )
            is None
        )
    await billing.request("GET", "/settings", actor="member")
    await billing.request(
        "PUT", f"/budgets/{budget_id}", actor="owner", json={"enabled": False}
    )
    async with billing.session() as session:
        assert (
            await guard.enforce_resource_request(
                session, request, model_name="limited", owner_principal_id=ORG
            )
            is None
        )


@pytest.mark.asyncio
async def test_gateway_checks_cached_identity_and_anonymous_public_budget(
    billing, monkeypatch
):
    """验证网关缓存命中校验、匿名 PUBLIC 流量硬预算拦截及缓存 TTL 动态缩短。"""
    today = datetime.now(timezone.utc).date()
    app = billing.app
    app.include_router(token.router, prefix="/token-auth")
    jwt_manager = JWTManager(secret_key="billing-test-signing-key-for-http")
    app.state.jwt_manager = jwt_manager
    gateway_token = "test-gateway-token"
    app.state.server_config = SimpleNamespace(
        gateway_mode=None,
        get_derived_gateway_token=lambda: gateway_token,
    )
    authenticate = AsyncMock(return_value=(None, None, "none", False))
    policy = AsyncMock(return_value=(AccessPolicyEnum.PUBLIC, None))
    monkeypatch.setattr(token, "_resolve_caller", authenticate)
    monkeypatch.setattr(
        token,
        "ModelRouteService",
        lambda session: SimpleNamespace(get_model_auth_info_by_name=policy),
    )
    model = "limited"
    connection = "192.0.2.1:1234"
    headers = {
        "x-higress-llm-model": model,
        GATEWAY_DOWNSTREAM_CONN_HEADER: connection,
        GATEWAY_AUTH_TOKEN_HEADER: gateway_token,
    }
    marker = jwt_manager.create_token(
        {
            "consumer": f"test-access.gpustack-{MEMBER}",
            "model": model,
            "conn": connection,
        }
    )
    marked = {**headers, AUTH_CACHE_HEADER: marker}

    await billing.seed(_usage(model, date=today, api_key_id=100))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        missing_token = {
            key: value
            for key, value in marked.items()
            if key != GATEWAY_AUTH_TOKEN_HEADER
        }
        assert (
            await client.get("/token-auth", headers=missing_token)
        ).status_code == 401
        assert (await client.get("/token-auth", headers=marked)).status_code == 200
        authenticate.assert_not_awaited()

        await billing.request(
            "POST",
            "/budgets",
            actor="owner",
            expected=(200, 201),
            json=_budget(scope_type="api_key", scope_id=100, hard_limit_enabled=True),
        )
        reply = await client.get("/token-auth", headers=marked)
        assert reply.status_code == 403, reply.text
        authenticate.assert_not_awaited()
        assert (await client.get("/token-auth", headers=headers)).status_code == 200

        response = await billing.request(
            "POST",
            "/budgets",
            expected=(200, 201),
            json=_budget(
                scope_type="platform",
                scope_id=None,
                owner_principal_id=None,
                limit_amount="10.25",
                hard_limit_enabled=True,
            ),
        )
        expiry_seconds = []
        original_create = jwt_manager.create_token

        def capture_expiry(payload, expires_delta=None):
            expiry_seconds.append(expires_delta.total_seconds())
            return original_create(payload, expires_delta=expires_delta)

        monkeypatch.setattr(jwt_manager, "create_token", capture_expiry)
        reply = await client.get("/token-auth", headers=headers)
        assert reply.status_code == 200, reply.text
        assert AUTH_CACHE_HEADER in reply.headers
        assert expiry_seconds == [5]
        await billing.request(
            "PUT", f"/budgets/{response.json()['id']}", json={"limit_amount": "10"}
        )
        reply = await client.get("/token-auth", headers=headers)
        assert reply.status_code == 403, reply.text


@pytest.mark.asyncio
async def test_billing_migration_upgrades_v1_schema_and_preserves_alerts(
    tmp_path, billing
):
    """验证从 v1 增量迁移到 v2 时幂等补列、隔离历史告警、重建四列唯一约束且保留旧告警。"""
    url = f"sqlite:///{tmp_path / 'v1_upgrade.db'}"
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE billing_schema_versions "
                    "(version VARCHAR(32) PRIMARY KEY, applied_at TIMESTAMP NOT NULL)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO billing_schema_versions "
                    "VALUES ('1', '2026-12-01 00:00:00')"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE billing_settings ("
                    "id INTEGER PRIMARY KEY, currency VARCHAR(8), "
                    "currency_symbol VARCHAR(8), usd_to_cny_rate NUMERIC(20,8), "
                    "token_unit_size INTEGER, default_input_price_per_1m NUMERIC(20,8), "
                    "default_cached_input_price_per_1m NUMERIC(20,8), "
                    "default_output_price_per_1m NUMERIC(20,8), "
                    "default_gpu_hour_price NUMERIC(20,8), "
                    "default_cpu_unit_hour_price NUMERIC(20,8), "
                    "default_storage_gb_day_price NUMERIC(20,8), "
                    "invoice_prefix VARCHAR(32), invoice_tax_rate NUMERIC(10,6), "
                    "allow_unpriced_fallback BOOLEAN, "
                    "created_at TIMESTAMP, updated_at TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE billing_budgets ("
                    "id INTEGER PRIMARY KEY, name VARCHAR(128), scope_type VARCHAR(32), "
                    "scope_id INTEGER, scope_label VARCHAR(255), "
                    "owner_principal_id INTEGER, period_type VARCHAR(32), "
                    "limit_amount NUMERIC(20,8), currency VARCHAR(8), "
                    "alert_thresholds JSON, hard_limit_enabled BOOLEAN, "
                    "webhook_url VARCHAR(512), enabled BOOLEAN, "
                    "created_at TIMESTAMP, updated_at TIMESTAMP)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO billing_budgets "
                    "(id, name, scope_type, scope_id, owner_principal_id, "
                    "period_type, limit_amount, currency, alert_thresholds, "
                    "hard_limit_enabled, enabled, created_at, updated_at) "
                    "VALUES (5, 'b', 'user', 1, 10, 'monthly', 100, 'CNY', "
                    "'[80]', 0, 1, '2026-12-01', '2026-12-01')"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE billing_budget_alerts ("
                    "id INTEGER PRIMARY KEY, budget_id INTEGER, "
                    "budget_name VARCHAR(128), owner_principal_id INTEGER, "
                    "period_key VARCHAR(32), threshold_percent INTEGER, "
                    "current_spend NUMERIC(20,8), limit_amount NUMERIC(20,8), "
                    "currency VARCHAR(8), status VARCHAR(32), "
                    "webhook_status VARCHAR(32), webhook_error TEXT, "
                    "acknowledged_by INTEGER, acknowledged_at TIMESTAMP, "
                    "created_at TIMESTAMP, "
                    "CONSTRAINT uix_billing_budget_alert_once "
                    "UNIQUE (budget_id, period_key, threshold_percent))"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX ix_billing_budget_alerts_budget_id "
                    "ON billing_budget_alerts (budget_id)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO billing_budget_alerts "
                    "(id, budget_id, budget_name, owner_principal_id, "
                    "period_key, threshold_percent, current_spend, "
                    "limit_amount, currency, status, webhook_status, created_at) "
                    "VALUES (1, 5, 'b', 10, '2026-12', 80, 90, 100, 'CNY', "
                    "'triggered', 'none', '2026-12-01')"
                )
            )
            conn.execute(
                text(
                    "CREATE TABLE billing_invoices ("
                    "id INTEGER PRIMARY KEY, invoice_no VARCHAR(64) UNIQUE, "
                    "idempotency_key VARCHAR(128) UNIQUE, "
                    "period_start DATE, period_end DATE, scope_type VARCHAR(32), "
                    "scope_id INTEGER, scope_name VARCHAR(255), "
                    "owner_principal_id INTEGER, currency VARCHAR(8), "
                    "subtotal_amount NUMERIC(20,8), tax_rate NUMERIC(10,6), "
                    "tax_amount NUMERIC(20,8), total_amount NUMERIC(20,8), "
                    "status VARCHAR(32), notes TEXT, issued_at TIMESTAMP, "
                    "paid_at TIMESTAMP, created_at TIMESTAMP, updated_at TIMESTAMP)"
                )
            )

        ctx = _plugin_context(
            FastAPI(), url.replace("sqlite://", "sqlite+aiosqlite://")
        )
        BillingPlugin.migrate(ctx)
        BillingPlugin.migrate(ctx)

        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT budget_id, budget_target_version, scope_type, scope_id "
                    "FROM billing_budget_alerts"
                )
            ).one()
            assert tuple(row) == (5, 0, "legacy_admin_only", None)
            versions = [
                r[0]
                for r in conn.execute(
                    text("SELECT version FROM billing_schema_versions ORDER BY version")
                ).all()
            ]
            assert versions == ["1", "5"]
            uqs = inspect(conn).get_unique_constraints("billing_budget_alerts")
            assert any(
                uq["column_names"]
                == [
                    "budget_id",
                    "budget_target_version",
                    "period_key",
                    "threshold_percent",
                ]
                for uq in uqs
            )
    finally:
        engine.dispose()

    migrated = create_async_engine(url.replace("sqlite://", "sqlite+aiosqlite://"))
    try:
        async with AsyncSession(migrated) as session:
            assert (
                await routes.visible_alerts(session, billing.contexts["member"]) == []
            )
            for actor in ("owner", "admin"):
                alerts = await routes.visible_alerts(session, billing.contexts[actor])
                assert [alert.id for alert in alerts] == [1]
    finally:
        await migrated.dispose()


@pytest.mark.asyncio
async def test_model_route_allocation_only_matches_llm_token(billing):
    """验证 model_route 分摊规则及项目硬预算仅匹配 llm_token，绝不误匹配算力与存储。"""
    today = datetime.now(timezone.utc).date()
    bucket = datetime(today.year, today.month, today.day, tzinfo=timezone.utc)
    gpu_row = _meter(MeteredUsage, 11, "gpu_instance", bucket, 3_600, 1)
    gpu_row.instance_type_name = "shared-name"
    await billing.seed(
        BillingProject(id=1, code="tok", name="TokenProj", owner_principal_id=ORG),
        BillingPricingRule(
            name="gpu",
            resource_category="gpu_instance",
            match_key="*",
            unit_price=Decimal("5"),
        ),
        BillingCostAllocation(
            name="route-only",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="shared-name",
            allocation_percent=Decimal("100"),
        ),
        BillingBudget(
            **_budget(scope_type="project", scope_id=1, hard_limit_enabled=True)
        ),
        _usage("shared-name", date=today),
        gpu_row,
    )
    chargeback = (
        await billing.request(
            "POST",
            "/chargeback",
            actor="owner",
            json=_report(start_date=today.isoformat(), end_date=today.isoformat()),
        )
    ).json()
    assert chargeback["total_cost"] == 15
    assert chargeback["allocated_cost"] == 10
    assert chargeback["unallocated_cost"] == 5

    request = SimpleNamespace(
        state=SimpleNamespace(user=billing.contexts["member"].user), headers={}
    )
    async with billing.session() as session:
        assert (
            await guard.enforce_resource_request(
                session,
                request,
                model_name="shared-name",
                owner_principal_id=ORG,
                resource_category="gpu_instance",
            )
            is None
        )


@pytest.mark.asyncio
async def test_pricing_effective_bounds_require_bucket_alignment(billing, monkeypatch):
    """验证定价生效时间必须对齐 Token 本地零点或算力/存储 UTC 整点，非法值返回 422。"""
    monkeypatch.setattr(envs, "TIMEZONE", "Asia/Shanghai")
    token_base = {
        "name": "tok-align",
        "resource_category": "llm_token",
        "match_key": "tok",
    }
    await billing.request(
        "POST",
        "/pricing-rules",
        expected=422,
        json={**token_base, "effective_from": "2026-12-09T00:00:00Z"},
    )
    await billing.request(
        "POST",
        "/pricing-rules",
        expected=(200, 201),
        json={
            **token_base,
            "effective_from": "2026-12-08T16:00:00Z",
            "effective_to": "2026-12-09T16:00:00Z",
        },
    )
    gpu_base = {
        "name": "gpu-align",
        "resource_category": "gpu_instance",
        "match_key": "*",
    }
    await billing.request(
        "POST",
        "/pricing-rules",
        expected=422,
        json={**gpu_base, "effective_from": "2026-12-09T01:30:00Z"},
    )
    await billing.request(
        "POST",
        "/pricing-rules",
        expected=(200, 201),
        json={
            **gpu_base,
            "effective_from": "2026-12-09T01:00:00Z",
            "effective_to": "2026-12-09T02:00:00Z",
        },
    )


@pytest.mark.asyncio
async def test_allocation_conserves_100_percent_without_priority_pruning(billing):
    """验证同维度多条分摊规则不被 priority 剪枝并守恒 100%，且组织规则覆盖平台规则。"""
    await billing.seed(
        BillingProject(id=1, code="p1", name="P1", owner_principal_id=ORG),
        BillingProject(id=2, code="p2", name="P2", owner_principal_id=ORG),
        BillingProject(id=3, code="p3", name="P3", owner_principal_id=None),
        BillingCostAllocation(
            name="org-40",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="shared",
            allocation_percent=Decimal("40"),
            priority=100,
        ),
        BillingCostAllocation(
            name="org-60",
            project_id=2,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="shared",
            allocation_percent=Decimal("60"),
            priority=50,
        ),
        BillingCostAllocation(
            name="platform-50",
            project_id=3,
            owner_principal_id=None,
            scope_type="model_route",
            scope_value="shared",
            allocation_percent=Decimal("50"),
            priority=999,
        ),
        _usage("shared"),
    )
    chargeback = (
        await billing.request("POST", "/chargeback", actor="owner", json=_report())
    ).json()
    assert chargeback["total_cost"] == 10
    assert chargeback["allocated_cost"] == 10
    assert chargeback["unallocated_cost"] == 0
    assert [
        (item["project_id"], item["allocated_cost"]) for item in chargeback["items"]
    ] == [(2, 6), (1, 4)]


@pytest.mark.asyncio
async def test_platform_user_invoice_is_isolated_from_personal_scope(billing):
    """验证平台管理员全局态生成的跨组织用户账单对个人上下文完全不可见。"""
    await billing.seed(
        _usage("org-m", consumer_principal_id=ORG),
        _usage("other-m", consumer_principal_id=OTHER_ORG),
        _usage("personal-m", consumer_principal_id=MEMBER),
        _usage("legacy-m", consumer_principal_id=None),
    )
    platform_inv = (
        await billing.request(
            "POST",
            "/invoices/generate",
            actor="admin",
            json=_invoice(scope_type="user", scope_id=MEMBER),
        )
    ).json()
    assert platform_inv["subtotal_amount"] == 40
    assert platform_inv["owner_principal_id"] is None

    mine = (await billing.request("GET", "/invoices", actor="personal")).json()["items"]
    assert mine == []
    await billing.request(
        "GET", f"/invoices/{platform_inv['id']}", actor="personal", expected=403
    )
    await billing.request(
        "GET", f"/invoices/{platform_inv['id']}/export", actor="personal", expected=403
    )

    personal_inv = (
        await billing.request(
            "POST",
            "/invoices/generate",
            actor="owner",
            json=_invoice(scope_type="user", scope_id=MEMBER),
        )
    ).json()
    assert personal_inv["subtotal_amount"] == 10
    assert (await billing.request("GET", "/invoices", actor="member")).json()["items"][
        0
    ]["id"] == personal_inv["id"]

    async with billing.session() as session:
        personal_facts = await budgets.scoped_facts(
            session, Report(start_date=DAY, end_date=DAY), "user", MEMBER, MEMBER
        )
        assert {f["model"] for f in personal_facts} == {"personal-m", "legacy-m"}


@pytest.mark.asyncio
async def test_budget_reassignment_increments_version_and_isolates_alerts(
    billing, monkeypatch
):
    """验证预算改绑目标主体后版本自增、旧告警不泄露给新主体且新主体正常触发告警。"""
    today = datetime.now(timezone.utc).date()
    monkeypatch.setattr(budgets, "notify", AsyncMock())
    await billing.seed(
        _usage("u-member", date=today, user_id=MEMBER),
        _usage("u-owner", date=today, user_id=OWNER),
    )
    created = (
        await billing.request(
            "POST",
            "/budgets",
            actor="owner",
            json=_budget(scope_type="user", scope_id=MEMBER),
        )
    ).json()
    assert created["target_version"] == 1
    await billing.request("POST", "/budgets/evaluate", actor="owner")

    reassigned = (
        await billing.request(
            "PUT",
            f"/budgets/{created['id']}",
            actor="owner",
            json={"scope_id": OWNER},
        )
    ).json()
    assert reassigned["target_version"] == 2
    await billing.request("POST", "/budgets/evaluate", actor="owner")

    member_alerts = (await billing.request("GET", "/alerts", actor="member")).json()[
        "items"
    ]
    assert len(member_alerts) == 1
    assert member_alerts[0]["budget_target_version"] == 1
    assert member_alerts[0]["scope_id"] == MEMBER

    async with billing.session() as session:
        all_alerts = (
            await session.exec(
                select(BillingBudgetAlert).order_by(
                    BillingBudgetAlert.budget_target_version
                )
            )
        ).all()
        assert [(a.budget_target_version, a.scope_id) for a in all_alerts] == [
            (1, MEMBER),
            (2, OWNER),
        ]


@pytest.mark.asyncio
async def test_pricing_rules_sync_and_visibility_isolate_private_routes(billing):
    """验证默认模型同步与价目表查询均隔离未授权私有路由，仅授权租户和全局管理员可见。"""
    await billing.seed(
        ModelRoute(
            id=1,
            name="pub-model",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        ),
        ModelRoute(
            id=2,
            name="authed-model",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.AUTHED,
        ),
        ModelRoute(
            id=3,
            name="priv-foreign",
            owner_principal_id=OTHER_ORG,
            access_policy=AccessPolicyEnum.ALLOWED_PRINCIPALS,
        ),
        ModelRoute(
            id=4,
            name="priv-granted",
            owner_principal_id=OTHER_ORG,
            access_policy=AccessPolicyEnum.ALLOWED_PRINCIPALS,
        ),
        ModelRoutePrincipalLink(route_id=4, principal_id=ORG),
        _usage(
            "priv-foreign",
            model_route_id=3,
            model_route_name="priv-foreign",
            consumer_principal_id=OTHER_ORG,
        ),
        BillingPricingRule(
            name="wildcard", resource_category="llm_token", match_key="*"
        ),
        BillingPricingRule(
            name="gpu-rule", resource_category="gpu_instance", match_key="*"
        ),
        BillingPricingRule(
            name="priv-foreign-rule",
            resource_category="llm_token",
            match_key="priv-foreign",
            model_route_id=3,
        ),
        BillingPricingRule(
            name="priv-granted-rule",
            resource_category="llm_token",
            match_key="priv-granted",
            model_route_id=4,
        ),
    )

    synced = (
        await billing.request("POST", "/pricing-rules/sync-models", json={})
    ).json()
    assert {item["match_key"] for item in synced["items"]} == {
        "authed-model",
        "pub-model",
    }

    org_rules = (await billing.request("GET", "/pricing-rules", actor="owner")).json()[
        "items"
    ]
    assert {r["name"] for r in org_rules} == {
        "wildcard",
        "gpu-rule",
        "priv-granted-rule",
        "authed-model",
        "pub-model",
    }
    admin_rules = (
        await billing.request("GET", "/pricing-rules", actor="admin")
    ).json()["items"]
    assert "priv-foreign-rule" in {r["name"] for r in admin_rules}

    synced_private = (
        await billing.request(
            "POST", "/pricing-rules/sync-models", json={"include_private": True}
        )
    ).json()
    assert synced_private["created"] == 0


@pytest.mark.asyncio
async def test_per_request_reconciliation_and_project_invoice_raw_fields(billing):
    """验证按次计费写入对账数据源与异常告警，且项目分摊账单按比例折算并保留 raw_*。"""
    await billing.seed(
        _rule(
            "img-rule",
            "img-model",
            operation="image_generation",
            per_request_price=Decimal("2"),
        ),
        _usage(
            "img-model",
            operation=OperationEnum.IMAGE_GENERATION,
            prompt_token_count=0,
            request_count=5,
        ),
        _usage(
            "chat-model",
            prompt_token_count=1000,
            prompt_cached_token_count=200,
            completion_token_count=400,
            request_count=3,
        ),
        BillingProject(id=1, code="p-half", name="Half", owner_principal_id=ORG),
        BillingCostAllocation(
            name="half-alloc",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="organization",
            scope_value=str(ORG),
            allocation_percent=Decimal("50"),
        ),
    )
    inv = (
        await billing.request(
            "POST",
            "/invoices/generate",
            actor="owner",
            json=_invoice(scope_type="project", scope_id=1),
        )
    ).json()
    items_by_name = {item["item_name"]: item for item in inv["items"]}
    img_item = items_by_name["img-model"]
    assert img_item["dimension_info"]["per_request_source"] == "details"
    assert (
        img_item["dimension_info"]["reconciliation_warning"]
        == "details_coverage_incomplete"
    )
    chat_item = items_by_name["chat-model"]
    assert (
        chat_item["input_tokens"],
        chat_item["cached_tokens"],
        chat_item["output_tokens"],
        chat_item["request_count"],
    ) == (500, 100, 200, 2)
    assert chat_item["dimension_info"]["raw_input_tokens"] == 1000
    assert chat_item["dimension_info"]["raw_cached_tokens"] == 200
    assert chat_item["dimension_info"]["raw_output_tokens"] == 400
    assert chat_item["dimension_info"]["raw_request_count"] == 3
    for field, exact in dict(
        input_tokens=500, cached_tokens=100, output_tokens=200, request_count="1.5"
    ).items():
        assert Decimal(chat_item["dimension_info"][f"allocated_{field}"]) == Decimal(
            exact
        )


@pytest.mark.asyncio
async def test_report_date_range_limit_and_sql_pushdown(billing):
    """验证报表跨度超过 1830 天返回 422，且资源类别与 API Key 下推过滤精准生效。"""
    await billing.request(
        "POST",
        "/summary",
        expected=422,
        json=_report(start_date="2020-01-01", end_date="2026-12-09"),
    )
    bucket = datetime(DAY.year, DAY.month, DAY.day, tzinfo=timezone.utc)
    await billing.seed(
        _usage("tok-a", api_key_id=100),
        _usage("tok-b", api_key_id=101),
        BillingPricingRule(
            name="gpu",
            resource_category="gpu_instance",
            match_key="*",
            unit_price=Decimal("4"),
        ),
        _meter(MeteredUsage, 9, "gpu_instance", bucket, 3_600, 1),
    )
    gpu_only = (
        await billing.request(
            "POST",
            "/summary",
            actor="owner",
            json=_report(filters={"resource_categories": ["gpu_instance"]}),
        )
    ).json()
    assert gpu_only["total_cost"] == 4
    assert gpu_only["token_cost"] == 0

    key_only = (
        await billing.request(
            "POST",
            "/summary",
            actor="owner",
            json=_report(filters={"api_key_ids": [100]}),
        )
    ).json()
    assert key_only["total_cost"] == 10
    assert key_only["gpu_instance_cost"] == 0


@pytest.mark.asyncio
async def test_budget_guard_retries_on_generation_change_and_isolates_locks(
    billing, monkeypatch
):
    """验证并发分预算加锁互不阻塞，且计算期间发生缓存失效时自动重算不缓存脏比率。"""
    today = datetime.now(timezone.utc).date()
    await billing.seed(
        _usage("m1", date=today, user_id=MEMBER),
        _usage("m2", date=today, user_id=OWNER),
        BillingBudget(
            **_budget(id=1, scope_type="user", scope_id=MEMBER, hard_limit_enabled=True)
        ),
        BillingBudget(
            **_budget(id=2, scope_type="user", scope_id=OWNER, hard_limit_enabled=True)
        ),
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    original_status = budgets.budget_status
    calls = {"budget_1": 0}

    async def blocked_status(session, b, **kwargs):
        if b.id == 1:
            calls["budget_1"] += 1
            if calls["budget_1"] == 1:
                entered.set()
                await release.wait()
                guard.invalidate()
        return await original_status(session, b, **kwargs)

    monkeypatch.setattr(budgets, "budget_status", blocked_status)
    req1 = SimpleNamespace(
        state=SimpleNamespace(user=billing.contexts["member"].user), headers={}
    )
    req2 = SimpleNamespace(
        state=SimpleNamespace(user=billing.contexts["owner"].user), headers={}
    )
    async with billing.session() as s1, billing.session() as s2:
        t1 = asyncio.create_task(
            guard.enforce_resource_request(
                s1, req1, model_name="m1", owner_principal_id=ORG
            )
        )
        await entered.wait()
        with pytest.raises(ForbiddenException):
            await guard.enforce_resource_request(
                s2,
                req2,
                model_name="m2",
                owner_principal_id=ORG,
                user=billing.contexts["owner"].user,
            )
        release.set()
        with pytest.raises(ForbiddenException):
            await t1
    assert calls["budget_1"] == 2


@pytest.mark.asyncio
async def test_gateway_marker_rejects_system_deleted_key_and_uses_signed_org(
    billing, monkeypatch
):
    """验证网关缓存标记拒绝 SYSTEM 主体与软删除密钥，并按签名 org_id 拦截组织预算。"""
    today = datetime.now(timezone.utc).date()
    await billing.seed(
        Principal(id=99, name="sys-worker", kind=PrincipalType.SYSTEM),
        ApiKey(
            id=101,
            name="deleted-key",
            access_key="deleted-ak",
            hashed_secret_key="h",
            user_id=MEMBER,
            owner_principal_id=ORG,
            deleted_at=utc_now(),
        ),
        _usage("cookie-model", date=today, consumer_principal_id=ORG),
        BillingBudget(**_budget(hard_limit_enabled=True, limit_amount="10.25")),
    )
    request = SimpleNamespace(headers={}, state=SimpleNamespace())
    async with billing.session() as session:
        for bad_consumer in ("gpustack-99", f"deleted-ak.gpustack-{MEMBER}"):
            with pytest.raises(ForbiddenException):
                await guard.enforce_for_gateway_marker(
                    session, request, bad_consumer, "cookie-model"
                )

    app = billing.app
    app.include_router(token.router, prefix="/token-auth")
    jwt_manager = JWTManager(secret_key="billing-test-signing-key-for-http")
    app.state.jwt_manager = jwt_manager
    gateway_token = "test-gateway-token"
    app.state.server_config = SimpleNamespace(
        gateway_mode=None, get_derived_gateway_token=lambda: gateway_token
    )
    monkeypatch.setattr(
        tenant, "_accessible_clusters", AsyncMock(return_value=(set(), set()))
    )
    authenticate = AsyncMock(return_value=billing.contexts["member"].user)
    monkeypatch.setattr(token, "authenticate_request", authenticate)
    monkeypatch.setattr(
        token,
        "ModelRouteService",
        lambda session: SimpleNamespace(
            get_model_auth_info_by_name=AsyncMock(
                return_value=(AccessPolicyEnum.PUBLIC, None)
            )
        ),
    )
    headers = {
        "x-higress-llm-model": "cookie-model",
        "x-organization-id": str(ORG),
        "x-request-id": "cookie-request",
        GATEWAY_DOWNSTREAM_CONN_HEADER: "192.0.2.1:2222",
        GATEWAY_AUTH_TOKEN_HEADER: gateway_token,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        first = await client.get(
            "/token-auth",
            headers={**headers, "cookie": f"{SESSION_COOKIE_NAME}=session-token"},
        )
        assert authenticate.await_args.kwargs["cookie_token"] == "session-token"
        assert first.status_code == 200
        claims = jwt_manager.decode_jwt_data(first.headers[AUTH_CACHE_HEADER])
        assert claims["org_id"] == ORG
        assert claims["org_header"] == str(ORG)

        await billing.seed(_usage("extra", date=today, consumer_principal_id=ORG))
        guard.invalidate()
        replay_headers = {
            "x-organization-id": str(ORG),
            "x-request-id": "cookie-request",
            "x-higress-llm-model": "cookie-model",
            GATEWAY_DOWNSTREAM_CONN_HEADER: "192.0.2.1:2222",
            GATEWAY_AUTH_TOKEN_HEADER: gateway_token,
            AUTH_CACHE_HEADER: first.headers[AUTH_CACHE_HEADER],
        }
        blocked = await client.get("/token-auth", headers=replay_headers)
        assert blocked.status_code == 403

        async with billing.session() as session:
            await session.exec(
                delete(PrincipalMembership).where(
                    PrincipalMembership.parent_principal_id == ORG,
                    PrincipalMembership.member_principal_id == MEMBER,
                )
            )
            await session.commit()
        fresh = await client.get("/token-auth", headers=headers)
        assert fresh.status_code == 403
        changed = await client.get(
            "/token-auth",
            headers={**replay_headers, "x-organization-id": str(OTHER_ORG)},
        )
        assert changed.status_code == 403
        assert "Invalid or unauthorized organization context" in changed.text
        await billing.seed(
            PrincipalMembership(
                parent_principal_id=OTHER_ORG,
                member_principal_id=MEMBER,
                role=OrgRole.MEMBER,
            ),
            BillingBudget(
                **_budget(
                    scope_id=OTHER_ORG,
                    owner_principal_id=OTHER_ORG,
                    hard_limit_enabled=True,
                    limit_amount="1",
                )
            ),
            _usage("other-spend", date=today, consumer_principal_id=OTHER_ORG),
        )
        guard.invalidate()
        switched = await client.get(
            "/token-auth",
            headers={**replay_headers, "x-organization-id": str(OTHER_ORG)},
        )
        assert switched.status_code == 403
        assert "Billing budget exceeded" in switched.text
        removed = await client.get("/token-auth", headers=replay_headers)
        assert removed.status_code == 403
        assert "Organization membership is no longer valid" in removed.text


@pytest.mark.asyncio
async def test_invoice_idempotency_conflict_returns_409(billing):
    """验证相同幂等键携带不同参数（备注或税率）时返回 409 Conflict。"""
    await billing.seed(_usage("local"))
    first = await billing.request(
        "POST",
        "/invoices/generate",
        actor="owner",
        json=_invoice(idempotency_key="k1", notes="v1"),
    )
    replay = await billing.request(
        "POST",
        "/invoices/generate",
        actor="owner",
        json=_invoice(idempotency_key="k1", notes="v1"),
    )
    assert replay.json()["id"] == first.json()["id"]
    await billing.request(
        "POST",
        "/invoices/generate",
        actor="owner",
        expected=409,
        json=_invoice(idempotency_key="k1", notes="v2"),
    )
    await billing.request(
        "POST",
        "/invoices/generate",
        actor="owner",
        expected=409,
        json=_invoice(idempotency_key="k1", notes="v1", tax_rate="0.1"),
    )


@pytest.mark.asyncio
async def test_webhook_uses_streaming_post_and_records_pending_status(
    billing, monkeypatch
):
    """验证 Webhook 发包前已落库 pending 状态，且流式发送不缓冲响应体。"""
    today = datetime.now(timezone.utc).date()
    await billing.seed(_usage("local", date=today))
    address_type = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "")
    monkeypatch.setattr(
        asyncio.get_running_loop(),
        "getaddrinfo",
        AsyncMock(return_value=[(*address_type, ("8.8.8.8", 443))]),
    )
    seen = {"stream_called": False, "pending_in_db": None}

    class _FakeResponse:
        def raise_for_status(self):
            return None

        async def aread(self):
            raise AssertionError("不得缓冲 Webhook 响应体")

    class _StreamCtx:
        async def __aenter__(self):
            async with billing.session() as session:
                alert = (await session.exec(select(BillingBudgetAlert))).first()
                seen["pending_in_db"] = alert.webhook_status if alert else None
            return _FakeResponse()

        async def __aexit__(self, *args):
            return False

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, **kwargs):
            assert method == "POST"
            seen["stream_called"] = True
            return _StreamCtx()

        async def post(self, *args, **kwargs):
            raise AssertionError("必须使用流式请求而非缓冲 post")

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    await billing.request(
        "POST",
        "/budgets",
        actor="owner",
        json=_budget(webhook_url="https://hooks.example.test/ok"),
    )
    await billing.request("POST", "/budgets/evaluate", actor="owner")
    alerts = (await billing.request("GET", "/alerts", actor="owner")).json()["items"]
    assert seen == {"stream_called": True, "pending_in_db": "pending"}
    assert alerts[0]["webhook_status"] == "sent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        dict(scope_id=OWNER),
        dict(limit_amount="200"),
        dict(currency="USD"),
        dict(alert_thresholds=[99]),
    ],
)
async def test_budget_evaluate_skips_stale_alert_when_reassigned_mid_flight(
    billing, monkeypatch, changes
):
    """验证预算目标或配置在评估期间变化时，回滚当前评估并丢弃旧快照告警。"""
    today = datetime.now(timezone.utc).date()
    await billing.seed(
        _usage("u-member", date=today, user_id=MEMBER),
        BillingBudget(**_budget(id=1, scope_type="user", scope_id=MEMBER)),
    )
    original_status = budgets.budget_status
    rollbacks = []

    async def mutate_mid_flight(session, snap):
        state = await original_status(session, snap)
        await billing.request("PUT", "/budgets/1", actor="owner", json=changes)
        rollback = AsyncMock(wraps=session.rollback)
        monkeypatch.setattr(session, "rollback", rollback)
        rollbacks.append(rollback)
        return state

    monkeypatch.setattr(budgets, "budget_status", mutate_mid_flight)
    result = (await billing.request("POST", "/budgets/evaluate", actor="owner")).json()
    assert result["new_alerts"] == 0
    assert len(rollbacks) == 1
    rollbacks[0].assert_awaited_once()
    assert (await billing.request("GET", "/alerts", actor="member")).json()[
        "items"
    ] == []
    assert (await billing.request("GET", "/alerts", actor="owner")).json()[
        "items"
    ] == []


@pytest.mark.asyncio
async def test_hard_budget_gateway_write_failure_returns_503(billing, monkeypatch):
    """活跃协调器写入失败时，硬预算管理接口返回 503。"""
    from gpustack.server import gateway_auth_reconciler

    apply = AsyncMock(side_effect=RuntimeError("CR write failed"))
    monkeypatch.setattr(
        gateway_auth_reconciler,
        "_active_reconciler",
        SimpleNamespace(_disabled=False, reconcile=apply),
    )
    response = await billing.request(
        "POST",
        "/budgets",
        actor="owner",
        expected=503,
        json=_budget(hard_limit_enabled=True),
    )
    apply.assert_awaited_once()
    assert "Failed to synchronize hard budget policy to gateway" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category,quantity", [("gpu_instance", 3600), ("persistent_volume", 1024 * 86400)]
)
async def test_management_key_does_not_override_resource_project(
    billing, category, quantity
):
    """管理密钥的分摊规则不会覆盖原计量主体对应的资源项目预算。"""
    await billing.seed(
        BillingProject(id=1, code="p", name="Resources", owner_principal_id=ORG),
        BillingProject(id=2, code="k", name="Key", owner_principal_id=ORG),
        BillingCostAllocation(
            name="resource",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="user" if category == "gpu_instance" else "resource_type",
            scope_value=str(MEMBER) if category == "gpu_instance" else category,
            allocation_percent=100,
        ),
        BillingCostAllocation(
            name="key",
            project_id=2,
            owner_principal_id=ORG,
            scope_type="api_key",
            scope_value="100",
            allocation_percent=100,
        ),
        BillingBudget(
            **_budget(
                scope_type="project",
                scope_id=1,
                hard_limit_enabled=True,
                limit_amount="1",
            )
        ),
        BillingPricingRule(
            name=category,
            resource_category=category,
            match_key="*",
            unit_price=Decimal("2"),
        ),
        _meter(
            MeteredUsage,
            1,
            category,
            datetime.combine(DAY, datetime.min.time(), timezone.utc),
            quantity,
        ),
    )
    async with billing.session() as session:
        key = await session.get(ApiKey, 100)
        request = SimpleNamespace(state=SimpleNamespace(api_key=key))
        with pytest.raises(ForbiddenException) as error:
            await guard.enforce_resource_request(
                session,
                request,
                owner_principal_id=ORG,
                resource_category=category,
                user=billing.contexts["owner"].user,
                actor_user_id=MEMBER,
            )

    assert error.value.message == "Billing budget exceeded"


@pytest.mark.asyncio
async def test_settings_exposes_rollup_timezone(billing, monkeypatch):
    """计费设置向客户端提供服务端汇总时区和偏移量。"""
    monkeypatch.setattr(envs, "TIMEZONE", "Asia/Shanghai")
    settings = (await billing.request("GET", "/settings", actor="member")).json()
    assert settings["rollup_timezone"] == "Asia/Shanghai"
    assert settings["rollup_utc_offset_minutes"] == 480


def test_v1_pricing_boundary_preflight(tmp_path, monkeypatch):
    """已启用的非对齐规则阻止升级，禁用后保留原时间并允许升级。"""
    monkeypatch.setattr(envs, "TIMEZONE", "UTC")
    url = f"sqlite:///{tmp_path / 'pricing.db'}"
    ctx = _plugin_context(FastAPI(), url)
    BillingPlugin.migrate(ctx)
    db = create_engine(url)
    try:
        with db.begin() as conn:
            conn.execute(text("UPDATE billing_schema_versions SET version = '1'"))
            rule = _rule(
                "noon",
                id=42,
                effective_from=datetime(2026, 12, 9, 12, tzinfo=timezone.utc),
            )
            conn.execute(
                BillingPricingRule.__table__.insert().values(**rule.model_dump())
            )
            aligned = _rule(
                "midnight",
                id=43,
                effective_from=datetime(2026, 12, 9, tzinfo=timezone.utc),
            )
            conn.execute(
                BillingPricingRule.__table__.insert().values(**aligned.model_dump())
            )
        with pytest.raises(RuntimeError, match=r"id=42 .*12:00:00"):
            BillingPlugin.migrate(ctx)
        with db.begin() as conn:
            assert (
                conn.execute(
                    text("SELECT version FROM billing_schema_versions")
                ).scalar_one()
                == "1"
            )
            conn.execute(
                text("UPDATE billing_pricing_rules SET enabled = FALSE WHERE id = 42")
            )
        BillingPlugin.migrate(ctx)
        with db.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT COUNT(*) FROM billing_schema_versions")
                ).scalar_one()
                == 2
            )
            assert "12:00:00" in str(
                conn.execute(
                    text(
                        "SELECT effective_from FROM billing_pricing_rules WHERE id = 42"
                    )
                ).scalar_one()
            )
    finally:
        db.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unfinished,completed,requests,warning",
    [(0, 3, 3, True), (2, 3, 3, False), (0, 6, 5, True)],
)
async def test_request_details_distribute_across_rollups(
    billing, unfinished, completed, requests, warning
):
    """共享键的汇总行按主键分配，区分缺失与未完成，并限制计费次数。"""
    op = OperationEnum.IMAGE_GENERATION
    instant = datetime.combine(DAY, datetime.min.time(), timezone.utc)
    await billing.seed(
        _rule("per-request", "img", operation=op, per_request_price=Decimal(1)),
        _usage("img", id=20, operation=op, request_count=3, prompt_token_count=0),
        _usage("img", id=10, operation=op, request_count=2, prompt_token_count=0),
        *(
            ModelUsageDetails(
                id=index + 1,
                model_name="img",
                user_id=MEMBER,
                consumer_principal_id=ORG,
                operation=op,
                date=DAY,
                prompt_token_count=0,
                completion_token_count=0,
                completed=index < completed,
                completed_at=instant,
            )
            for index in range(completed + unfinished)
        ),
    )
    response = await billing.request(
        "POST", "/invoices/generate", actor="owner", json=_invoice()
    )
    first, second = response.json()["items"]
    assert [first["request_count"], second["request_count"]] == [2, requests - 2]
    assert "reconciliation_warning" not in first["dimension_info"]
    assert second["dimension_info"].get("reconciliation_warning") == (
        "details_coverage_incomplete" if warning else None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("dialect", ["postgresql", "mysql"])
async def test_invoice_generation_reopens_repeatable_read_on_serialization_conflict(
    billing, monkeypatch, dialect
):
    """序列化冲突后重开连接和可重复读快照，成功时返回重试结果。"""
    from unittest.mock import MagicMock

    connection = MagicMock()
    connection.execution_options = AsyncMock(return_value=connection)
    engine = MagicMock()
    engine.connect.return_value.__aenter__.return_value = connection
    session = SimpleNamespace(
        bind=engine,
        get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name=dialect)),
    )
    snapshot = AsyncMock()
    session_type = MagicMock()
    session_type.return_value.__aenter__.return_value = snapshot
    monkeypatch.setattr(routes, "AsyncSession", session_type)
    error = RuntimeError("serialization conflict")
    error.sqlstate = "40001"
    generate_once = AsyncMock(side_effect=[DBAPIError(None, None, error), {"id": 1}])
    monkeypatch.setattr(routes, "_generate_invoice_once", generate_once)
    result = await routes.generate(
        routes.InvoiceRequest(**_invoice()), session, billing.contexts["owner"]
    )
    assert result == {"id": 1}
    assert engine.connect.call_count == generate_once.await_count == 2
    assert [call.kwargs for call in connection.execution_options.await_args_list] == [
        {"isolation_level": "REPEATABLE READ"}
    ] * 2
    snapshot.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_budget_guard_rejects_after_five_generation_conflicts(
    billing, monkeypatch
):
    """代际持续变化时耗尽五次机会并返回 503。"""
    local_guard = budgets.BudgetGuard()

    async def invalidate(*args):
        local_guard.invalidate()
        return (), False

    evaluate = AsyncMock(side_effect=invalidate)
    monkeypatch.setattr(local_guard, "_evaluate", evaluate)
    async with billing.session() as session:
        with pytest.raises(ServiceUnavailableException) as error:
            await local_guard.enforce_resource_request(
                session,
                None,
                user=billing.contexts["member"].user,
                owner_principal_id=ORG,
            )
    assert error.value.status_code == 503
    assert evaluate.await_count == 5


@pytest.mark.asyncio
async def test_invoice_rejects_period_over_1830_days(billing):
    """账单生成的跨度限制与报表一致。"""
    await billing.request(
        "POST",
        "/invoices/generate",
        actor="owner",
        expected=422,
        json=_invoice(period_start="2020-01-01", period_end=DAY.isoformat()),
    )


@pytest.mark.asyncio
async def test_report_aggregates_each_live_archive_pair_in_sql(billing):
    """明细和资源各用一条联合聚合 SQL，后端不逐行读取原始事实。"""
    await billing.seed(
        _usage("img", operation=OperationEnum.IMAGE_GENERATION),
        _rule("per-request", "img", per_request_price=Decimal(1)),
    )
    db = billing.session.kw["bind"].sync_engine
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    event.listen(db, "before_cursor_execute", capture)
    try:
        await billing.request("POST", "/breakdown", json=_report())
    finally:
        event.remove(db, "before_cursor_execute", capture)
    for table in ("metered_usage", "model_usage_details"):
        queries = [sql for sql in statements if table in sql and "group by" in sql]
        assert len(queries) == 1
        assert f"{table}_archive" in queries[0] and "union" in queries[0]


@pytest.mark.asyncio
async def test_legacy_invoice_retries_require_provable_matching_parameters(billing):
    """旧账单没有指纹时，仅在可核实字段和显式税率全部相同时复用。"""
    payload = _invoice(idempotency_key="legacy", notes="note", tax_rate="0.1")
    response = await billing.request(
        "POST", "/invoices/generate", actor="owner", json=payload
    )
    invoice_id = response.json()["id"]
    async with billing.session() as session:
        invoice = await session.get(BillingInvoice, invoice_id)
        invoice.idempotency_fingerprint = None
        await session.commit()
    replay = await billing.request(
        "POST", "/invoices/generate", actor="owner", json=payload
    )
    assert replay.json()["id"] == invoice_id
    for changes in (dict(notes="different"), dict(tax_rate=None), dict(tax_rate="0.2")):
        await billing.request(
            "POST",
            "/invoices/generate",
            actor="owner",
            expected=409,
            json={**payload, **changes},
        )


@pytest.mark.asyncio
async def test_projects_search_filters_before_pagination(billing):
    """按名称、编码、成本中心和数字 ID 搜索后执行组织过滤与分页。"""
    await billing.seed(
        BillingProject(id=11, code="x", name="Search Thing", owner_principal_id=ORG),
        BillingProject(id=12, code="search-code", name="Other", owner_principal_id=ORG),
        BillingProject(
            id=13,
            code="y",
            name="Another",
            cost_center="search-finance",
            owner_principal_id=OTHER_ORG,
        ),
        BillingProject(id=14, code="platform", name="Search Platform"),
    )
    ids = set()
    for page in (1, 2, 3):
        response = await billing.request(
            "GET",
            f"/projects?search=search&require_org_owner=true&perPage=1&page={page}",
        )
        body = response.json()
        assert body["pagination"]["total"] == 3
        assert len(body["items"]) == 1
        ids.add(body["items"][0]["id"])
    assert ids == {11, 12, 13}
    response = await billing.request("GET", "/projects?search=12")
    assert [row["id"] for row in response.json()["items"]] == [12]


@pytest.mark.asyncio
async def test_same_name_pricing_rules_keep_exact_route_identity(billing):
    """同名模型各自绑定路由 ID，某条路由收紧访问策略后仅隐藏其价目。"""
    await billing.seed(
        ModelRoute(
            id=1,
            name="shared",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        ),
        ModelRoute(
            id=2,
            name="shared",
            owner_principal_id=OTHER_ORG,
            access_policy=AccessPolicyEnum.AUTHED,
        ),
    )
    synced = await billing.request("POST", "/pricing-rules/sync-models", json={})
    assert {rule["model_route_id"] for rule in synced.json()["items"]} == {1, 2}
    async with billing.session() as session:
        route = await session.get(ModelRoute, 2)
        route.access_policy = AccessPolicyEnum.ALLOWED_PRINCIPALS
        await session.commit()
    listed = await billing.request("GET", "/pricing-rules", actor="owner")
    assert [rule["model_route_id"] for rule in listed.json()["items"]] == [1]


@pytest.mark.asyncio
async def test_filter_by_renamed_route_keeps_older_details(billing):
    """按日内改名后的路由名筛选时保留同一关联键的旧明细。"""
    instant = datetime.combine(DAY, datetime.min.time(), timezone.utc)
    op = OperationEnum.IMAGE_GENERATION
    await billing.seed(
        _rule("per-request", "new-name", per_request_price=Decimal("2")),
        _usage(
            "same-model",
            model_route_id=45,
            model_route_name="new-name",
            operation=op,
            request_count=2,
            prompt_token_count=0,
        ),
        *(
            ModelUsageDetails(
                model_name="same-model",
                model_route_id=45,
                model_route_name=label,
                operation=op,
                user_id=MEMBER,
                consumer_principal_id=ORG,
                date=DAY,
                completed=True,
                completed_at=instant,
                prompt_token_count=0,
                completion_token_count=0,
            )
            for label in ("old-name", "new-name")
        ),
    )
    result = await billing.request(
        "POST",
        "/summary",
        actor="owner",
        json=_report(filters=dict(model_names=["new-name"])),
    )
    assert result.json()["total_cost_str"] == "4.00000000"
    assert result.json()["api_requests"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT"])
async def test_budget_activation_waits_for_gateway_gate(billing, monkeypatch, method):
    """新建或启用预算时，门禁写入失败不得持久化已启用预算。"""
    from gpustack.server import gateway_auth_reconciler as gateway

    path = "/budgets" if method == "POST" else "/budgets/91"
    payload = _budget(hard_limit_enabled=True)
    if method == "PUT":
        await billing.seed(BillingBudget(**_budget(id=91)))
        payload = {"hard_limit_enabled": True}
    states = []

    async def reconcile():
        async with billing.session() as db:
            required, applied, gate = await gateway._gateway_generations(db)
            rows = (await db.exec(select(BillingBudget))).all()
            active = any(row.enabled and row.hard_limit_enabled for row in rows)
            states.append((required, applied, gate, active))
            if len(states) == 1:
                raise RuntimeError("CR unavailable")
            await gateway._confirm_gateway_generation(db, required)

    monkeypatch.setattr(
        gateway,
        "_active_reconciler",
        SimpleNamespace(_disabled=False, reconcile=reconcile),
    )
    await billing.request(method, path, actor="owner", expected=503, json=payload)
    async with billing.session() as db:
        rows = (await db.exec(select(BillingBudget))).all()
        assert len(rows) == (method == "PUT")
        assert not any(row.enabled and row.hard_limit_enabled for row in rows)
    await billing.request(method, path, actor="owner", json=payload)
    assert states == [(1, 0, 1, False), (2, 0, 2, False), (3, 2, 0, True)]


@pytest.mark.asyncio
async def test_gateway_follower_waits_for_commit_and_times_out(billing, monkeypatch):
    """Follower 必须从新读事务看到 Leader 回执才能返回成功。"""
    from fastapi import HTTPException
    from gpustack.server import gateway_auth_reconciler as gateway

    monkeypatch.setattr(gateway, "_active_reconciler", None)
    monkeypatch.setattr(
        gateway, "get_global_config", lambda: SimpleNamespace(gateway_mode="external")
    )
    notify = AsyncMock()
    monkeypatch.setattr(gateway, "notify_gateway_budget_change", notify)
    sync = gateway.sync_gateway_auth_now

    async def short_sync(db, required):
        return await sync(db, required, timeout=0.02)

    monkeypatch.setattr(gateway, "sync_gateway_auth_now", short_sync)
    async with billing.session() as writer:
        cfg = await writer.get(BillingSettings, 1)
        cfg.gateway_sync_required_gen = 1
        await writer.commit()
        with pytest.raises(HTTPException) as failure:
            await routes.request_gateway_auth_sync(writer, 1)
        assert failure.value.status_code == 503

        async def leader_applies():
            await asyncio.sleep(0.01)
            async with billing.session() as leader:
                await gateway._confirm_gateway_generation(leader, 1)

        leader = asyncio.create_task(leader_applies())
        await sync(writer, 1, timeout=1)
        await leader
        assert notify.await_count == 2


@pytest.mark.asyncio
async def test_explicit_null_actor_preserves_resource_budget_scope(billing):
    """缺失实例创建者时，只校验实际资源归属而不借用操作人身份。"""
    await billing.seed(
        BillingBudget(
            **_budget(
                id=1,
                scope_type="user",
                scope_id=OWNER,
                hard_limit_enabled=True,
                limit_amount="1",
            )
        ),
        _usage("owner-model", user_id=OWNER),
    )
    async with billing.session() as session:
        kwargs = dict(
            owner_principal_id=ORG,
            resource_category="cpu_instance",
            user=billing.contexts["owner"].user,
        )
        with pytest.raises(ForbiddenException):
            await guard.enforce_resource_request(session, None, **kwargs)
        assert (
            await guard.enforce_resource_request(
                session, None, actor_user_id=None, **kwargs
            )
            is None
        )
        await billing.seed(
            BillingBudget(**_budget(id=2, hard_limit_enabled=True, limit_amount="1"))
        )
        guard.invalidate()
        with pytest.raises(ForbiddenException):
            await guard.enforce_resource_request(
                session, None, actor_user_id=None, **kwargs
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rule_key, matched",
    [("base-model", False), ("v23-route", True), ("org/v23-route", True)],
)
async def test_qualified_route_hits_same_project_as_bare_usage(
    billing, monkeypatch, rule_key, matched
):
    """完整组织路由在直连守卫和网关鉴权均命中裸名项目硬预算。"""
    await billing.seed(
        ModelRoute(
            id=121,
            name="v23-route",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        ),
        BillingProject(id=1, code="llm", name="LLM", owner_principal_id=ORG),
        BillingCostAllocation(
            name="route",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value=rule_key,
            model_route_id=121 if matched else None,
            allocation_percent=100,
        ),
        BillingBudget(
            **_budget(
                scope_type="project",
                scope_id=1,
                hard_limit_enabled=True,
                limit_amount="1",
            )
        ),
        _usage("base-model", model_route_id=121, model_route_name="v23-route"),
    )
    user = billing.contexts["member"].user
    report = await billing.request("POST", "/chargeback", actor="owner", json=_report())
    assert report.json()["allocated_cost"] == (10 if matched else 0)
    async with billing.session() as session:

        async def admit():
            return await guard.enforce_resource_request(
                session,
                None,
                model_name="org/v23-route",
                owner_principal_id=ORG,
                user=user,
            )

        if matched:
            with pytest.raises(ForbiddenException):
                await admit()
        else:
            assert await admit() is None

    monkeypatch.setattr(
        token.ModelRouteService,
        "get_model_auth_info_by_name",
        AsyncMock(return_value=(AccessPolicyEnum.PUBLIC, None)),
    )
    app = billing.app
    app.include_router(token.router, prefix="/token-auth")
    app.state.jwt_manager = JWTManager(secret_key="billing-test-signing-key-for-http")
    app.state.server_config = SimpleNamespace(
        gateway_mode=None, get_derived_gateway_token=lambda: "test"
    )
    monkeypatch.setattr(
        tenant, "_accessible_clusters", AsyncMock(return_value=(set(), set()))
    )
    monkeypatch.setattr(token, "authenticate_request", AsyncMock(return_value=user))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        headers = {
            GATEWAY_AUTH_TOKEN_HEADER: "test",
            "x-higress-llm-model": "org/v23-route",
            "x-request-id": "v23-route-request",
            "cookie": f"{SESSION_COOKIE_NAME}=session-token",
        }
        for org in ("invalid", f"+{ORG}", "999999999999", str(OTHER_ORG), str(ORG)):
            response = await client.get(
                "/token-auth", headers={**headers, "x-organization-id": org}
            )
            if org == str(ORG) and not matched:
                assert response.status_code == 200
                continue
            assert response.status_code == 403
            message = (
                "Billing budget exceeded"
                if org == str(ORG)
                else "Invalid or unauthorized organization context"
            )
            assert message in response.text


@pytest.mark.asyncio
async def test_default_sync_binds_public_route_with_hidden_same_name(billing):
    """存在不可见同名路由时，隐藏裸名价目并为公开路由单独建立明确绑定。"""
    await billing.seed(
        ModelRoute(
            id=101,
            name="same",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        ),
        ModelRoute(
            id=102,
            name="same",
            owner_principal_id=OTHER_ORG,
            access_policy=AccessPolicyEnum.ALLOWED_PRINCIPALS,
        ),
        _rule("legacy", "same"),
    )
    synced = await billing.request("POST", "/pricing-rules/sync-models", json={})
    assert [rule["model_route_id"] for rule in synced.json()["items"]] == [101]
    for actor, names in (
        ("owner", {"same (#101)"}),
        ("admin", {"same (#101)", "legacy"}),
    ):
        listing = await billing.request("GET", "/pricing-rules", actor=actor)
        assert {r["name"] for r in listing.json()["items"]} == names


@pytest.mark.asyncio
async def test_total_hard_budget_refreshes_late_usage_and_external_price(
    billing, monkeypatch
):
    """热窗口接收昨日迟到用量，跨进程价格修改后重算冻结历史。"""
    sealed_day = date(2026, 12, 6)
    hot_start = date(2026, 12, 7)
    yesterday = date(2026, 12, 8)
    monkeypatch.setattr(
        budgets, "utc_now", lambda: datetime(2026, 12, 9, tzinfo=timezone.utc)
    )
    await billing.seed(
        BillingBudget(**_budget(hard_limit_enabled=True, limit_amount="100")),
        _usage("history", date=sealed_day),
    )
    track = AsyncMock(wraps=budgets.scoped_facts)
    monkeypatch.setattr(budgets, "scoped_facts", track)

    async def read():
        async with billing.session() as session:
            return await guard.enforce_resource_request(
                session,
                None,
                owner_principal_id=ORG,
                user=billing.contexts["member"].user,
            )

    assert await read() == 10
    await billing.seed(_usage("late", date=yesterday, prompt_token_count=2_000_000))
    guard._deadline = 0
    assert await read() == 30
    assert [call.args[1].start_date for call in track.await_args_list] == [
        sealed_day,
        hot_start,
        hot_start,
    ]
    async with billing.session() as writer:
        cfg = await writer.get(BillingSettings, 1)
        cfg.default_input_price_per_1m = Decimal("30")
        cfg.config_version += 1
        await writer.commit()
    guard._deadline = 0
    assert await read() == 90
    assert [call.args[1].start_date for call in track.await_args_list][-2:] == [
        sealed_day,
        hot_start,
    ]

    async with billing.session() as writer:
        cfg = await writer.get(BillingSettings, 1)
        cfg.currency = "USD"
        cfg.default_input_price_per_1m = Decimal("4")
        cfg.config_version += 1
        await writer.commit()
    guard._deadline = 0
    assert await read() == Decimal("86.4")


@pytest.mark.asyncio
async def test_invoice_replay_does_not_revalidate_former_member(billing):
    """目标成员退出后，同参重试返回冻结账单，异参仍返回冲突。"""
    payload = _invoice(
        scope_type="user", scope_id=MEMBER, idempotency_key="former-member"
    )
    created = await billing.request(
        "POST", "/invoices/generate", actor="owner", json=payload
    )
    async with billing.session() as session:
        await session.exec(
            delete(PrincipalMembership).where(
                PrincipalMembership.parent_principal_id == ORG,
                PrincipalMembership.member_principal_id == MEMBER,
            )
        )
        await session.commit()
    replay = await billing.request(
        "POST", "/invoices/generate", actor="owner", json=payload
    )
    assert replay.json() == created.json()
    await billing.request(
        "POST",
        "/invoices/generate",
        actor="owner",
        expected=409,
        json={**payload, "notes": "changed"},
    )


@pytest.mark.asyncio
async def test_allocation_infers_owner_from_authorized_project(billing):
    """新增和编辑分摊时由项目补全归属，并拒绝显式不匹配组织。"""
    await billing.seed(
        BillingProject(id=80, code="later", name="Later", owner_principal_id=ORG)
    )
    payload = _allocation(80, scope_type="organization", scope_value=str(ORG))
    created = (
        await billing.request("POST", "/allocations", actor="owner", json=payload)
    ).json()
    assert created["owner_principal_id"] == ORG
    path = f"/allocations/{created['id']}"
    changed = (
        await billing.request("PUT", path, actor="owner", json={"name": "changed"})
    ).json()
    assert changed["owner_principal_id"] == ORG
    await billing.request(
        "PUT", path, actor="owner", expected=403, json={"owner_principal_id": OTHER_ORG}
    )


@pytest.mark.asyncio
async def test_metrics_ignores_forged_or_stale_org_attribution(billing):
    """网关上报的无密钥归属仅在组织有效且操作者仍有权时写入快照。"""
    from gpustack.billing.org_grants import record_authorized_org_grant
    from gpustack.server.metrics_collector import (
        ModelUsageMetrics,
        _build_metric_snapshot,
        _metric_org_key,
        _verified_metric_orgs,
    )

    user = billing.contexts["member"].user
    users = {user.id: user}
    snapshots = [
        ModelUsageMetrics(model="metrics", user_id=user.id, organization_id=org_id)
        for org_id in (str(ORG), str(OTHER_ORG), "999999999999", f"+{ORG}")
    ]
    async with billing.session() as session:
        valid = await _verified_metric_orgs(session, snapshots, users, {})
        assert valid == {(user.id, str(ORG), None, None): ORG}
        await session.exec(
            delete(PrincipalMembership).where(
                PrincipalMembership.parent_principal_id == ORG,
                PrincipalMembership.member_principal_id == MEMBER,
            )
        )
        await session.commit()
        verified = await _verified_metric_orgs(session, snapshots, users, {})
        assert verified == {}
        record_authorized_org_grant(user.id, ORG)
        assert await _verified_metric_orgs(session, snapshots, users, {}) == {}
        snapshots[0].request_id = "accepted"
        record_authorized_org_grant(user.id, ORG, request_id="accepted")
        verified = await _verified_metric_orgs(session, snapshots, users, {})
        assert verified == {(user.id, str(ORG), "accepted", None): ORG}
    for metric in snapshots:
        snapshot = _build_metric_snapshot(
            metric,
            {},
            {},
            users,
            {},
            {},
            {},
            {},
            verified.get(_metric_org_key(metric)),
        )
        assert snapshot["consumer_principal_id"] == (
            ORG if metric.organization_id == str(ORG) else MEMBER
        )


@pytest.mark.asyncio
async def test_meter_archive_precedence_survives_consumer_filter(billing, caplog):
    """重复主键只按归档值结算，归档移出组织范围时不使用热表归属。"""
    instant = datetime.combine(DAY, datetime.min.time(), timezone.utc)
    archived_other_org = _meter(MeteredUsageArchive, 2, "gpu_instance", instant, 60)
    archived_other_org.consumer_principal_id = OTHER_ORG
    await billing.seed(
        BillingPricingRule(
            name="gpu",
            resource_category="gpu_instance",
            match_key="*",
            unit_price=Decimal(3600),
        ),
        _meter(MeteredUsage, 1, "gpu_instance", instant, 75),
        _meter(MeteredUsageArchive, 1, "gpu_instance", instant, 50),
        _meter(MeteredUsage, 2, "gpu_instance", instant, 100),
        archived_other_org,
    )
    result = await billing.request("POST", "/summary", actor="owner", json=_report())
    assert result.json()["total_cost_str"] == "50.00000000"
    assert "1 conflicting archived IDs in metered_usage" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe",
    [
        "old",
        "open",
        "public",
        "unrestricted",
        "replica",
        "unconfigured",
        "disabled-filter",
        "disabled-route",
        "missing-chain",
    ],
)
async def test_budget_activation_requires_envoy_confirmation(
    billing, monkeypatch, unsafe
):
    """只确认网关对象写入时不能激活预算，所有副本收敛后可重试。"""
    import json
    from gpustack.schemas.config import GatewayModeEnum
    from gpustack.server import gateway_auth_reconciler as gateway

    monkeypatch.setattr(gateway, "_ENVOY_VERIFY_TIMEOUT", 0.05)
    monkeypatch.setattr(gateway, "_ENVOY_VERIFY_POLL", 0.005)
    cfg = SimpleNamespace(
        gateway_mode=GatewayModeEnum.external,
        gateway_namespace="gateway",
        get_namespace=lambda: "gateway",
    )
    updated = False
    set_urls = "http://one,http://two" if unsafe == "replica" else "http://one"
    if unsafe == "unconfigured":
        monkeypatch.delenv("GPUSTACK_BILLING_ENVOY_ADMIN_URLS", raising=False)
    else:
        monkeypatch.setenv("GPUSTACK_BILLING_ENVOY_ADMIN_URLS", set_urls)
    original_client = httpx.AsyncClient
    required = 0
    calls = []

    def envoy_response(request):
        calls.append(request.url.host)
        stale = not updated and (unsafe != "replica" or request.url.host == "two")
        name = f"gateway.{gateway.ext_auth_resource_name}"
        default = dict(
            billing_sync_generation=required
            - int(stale and unsafe in ("old", "replica")),
            failure_mode_allow_authenticated=False,
            local_auth={
                "keys": {"key": {"unrestricted": stale and unsafe == "unrestricted"}}
            },
        )
        http_filter = dict(
            name=name,
            typed_config={
                "config": {
                    "fail_open": stale and unsafe == "open",
                    "configuration": {"value": json.dumps(default)},
                }
            },
        )
        http_filter["disabled"] = stale and unsafe == "disabled-filter"
        chains = [{"filters": [{"typed_config": {"http_filters": [http_filter]}}]}]
        if stale and unsafe == "missing-chain":
            chains.append({"filters": [{"typed_config": {"http_filters": []}}]})
        listener = {"active_state": {"listener": {"filter_chains": chains}}}
        configs = [{"dynamic_listeners": [listener]}]
        if stale and unsafe == "public":
            configs.append(
                {
                    "routes": [
                        {"typed_per_filter_config": {name: {"access_policy": "public"}}}
                    ]
                }
            )
        if stale and unsafe == "disabled-route":
            configs.append(
                {
                    "virtual_hosts": [
                        {
                            "typed_per_filter_config": {
                                name: {"config": {"disabled": True}}
                            },
                        }
                    ]
                }
            )
        return httpx.Response(200, json={"configs": configs})

    def client(**kwargs):
        assert kwargs == {"trust_env": False, "timeout": 3.0}
        return original_client(transport=httpx.MockTransport(envoy_response), **kwargs)

    async def ensure_plugin(**kwargs):
        nonlocal required
        config = kwargs["spec_diff"].keywords
        required = config["required_gen"]
        assert config["fail_closed"] and kwargs["strict_managed"]

    reconciler = gateway.GatewayAuthReconciler.__new__(gateway.GatewayAuthReconciler)
    reconciler._config = cfg
    reconciler._disabled = False
    reconciler._budget = 1_000_000
    reconciler._extensions_api = None
    reconciler._registry = None
    reconciler._applied_state = None
    monkeypatch.setattr(gateway, "async_session", billing.session)
    monkeypatch.setattr(gateway, "ensure_wasm_plugin", ensure_plugin)
    monkeypatch.setattr(
        gateway, "build_local_auth_tables", AsyncMock(return_value=({}, {}))
    )
    monkeypatch.setattr(gateway, "build_skippable_routes", AsyncMock(return_value=[]))
    monkeypatch.setattr(gateway, "_active_reconciler", reconciler)
    monkeypatch.setattr(gateway.httpx, "AsyncClient", client)
    payload = _budget(hard_limit_enabled=True)
    await billing.request("POST", "/budgets", actor="owner", expected=503, json=payload)
    async with billing.session() as session:
        assert (await session.exec(select(BillingBudget))).all() == []
        assert await gateway._gateway_generations(session) == (1, 0, 1)
    if unsafe == "replica":
        assert set(calls) == {"one", "two"}
    updated = True
    monkeypatch.setenv("GPUSTACK_BILLING_ENVOY_ADMIN_URLS", set_urls)
    await billing.request("POST", "/budgets", actor="owner", json=payload)


@pytest.mark.asyncio
async def test_route_allocation_binding_survives_rename(billing, monkeypatch):
    """准入和刷盘快照通过同一主键分摊，改名后仍能更新原比例。"""
    from gpustack.server import metrics_collector as collector

    monkeypatch.setattr(
        budgets, "utc_now", lambda: datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
    )
    await billing.seed(
        ModelRoute(
            id=121,
            name="before",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        ),
        ModelRoute(
            id=122,
            name="before",
            owner_principal_id=OTHER_ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        ),
        BillingProject(id=1, code="p", name="Project", owner_principal_id=ORG),
        BillingProject(id=2, code="q", name="Other", owner_principal_id=ORG),
        BillingBudget(
            **_budget(
                scope_type="project",
                scope_id=1,
                hard_limit_enabled=True,
                limit_amount="100",
            )
        ),
    )
    allocation = dict(
        name="route", project_id=1, scope_type="model_route", allocation_percent="75"
    )
    for invalid in ("before", "missing"):
        await billing.request(
            "POST",
            "/allocations",
            actor="owner",
            expected=422,
            json={**allocation, "scope_value": invalid},
        )
    created = (
        await billing.request(
            "POST",
            "/allocations",
            actor="owner",
            json={**allocation, "scope_value": "org/before"},
        )
    ).json()
    assert created["model_route_id"] == 121
    user = billing.contexts["member"].user

    async def admit(name):
        async with billing.session() as db:
            return await guard.enforce_resource_request(
                db, None, user=user, owner_principal_id=ORG, model_name=name
            )

    assert await admit("org/before") == 0
    metric = collector.ModelUsageMetrics(
        model="base", model_route_id=121, model_route_name="before", user_id=MEMBER
    )
    async with billing.session() as db:
        route = await db.get(ModelRoute, 121)
        route.name = "after"
        await db.commit()
    snapshot = collector._build_metric_snapshot(
        metric, {}, {}, {MEMBER: user}, {}, {}, {121: "after"}, {121: ORG}, ORG
    )
    assert snapshot["model_route_name"] == "before"
    await billing.seed(
        _usage(
            "base", model_route_id=121, model_route_name=snapshot["model_route_name"]
        ),
        BillingCostAllocation(
            name="legacy",
            project_id=2,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="before",
            allocation_percent=100,
            priority=999,
        ),
    )
    guard._deadline = 0
    assert await admit("org/after") == Decimal("7.5")
    summary = (
        await billing.request("POST", "/chargeback", actor="owner", json=_report())
    ).json()
    assert summary["allocated_cost"] == 7.5
    assert [
        (item["project_id"], item["allocated_cost"]) for item in summary["items"]
    ] == [(1, 7.5)]
    await billing.request(
        "POST",
        "/allocations",
        actor="owner",
        expected=422,
        json={**allocation, "scope_value": "org/after"},
    )
    edited = (
        await billing.request(
            "PUT",
            f"/allocations/{created['id']}",
            actor="owner",
            json={"allocation_percent": "80"},
        )
    ).json()
    assert edited["model_route_id"] == 121
    assert edited["allocation_percent"] == 80


def test_sealed_day_moves_only_after_48_hours():
    """新的一天只有在结束满 48 小时后才被封存。"""
    before = datetime(2026, 12, 9, 23, 55, tzinfo=timezone.utc)
    after = datetime(2026, 12, 10, 0, 5, tzinfo=timezone.utc)
    assert budgets.sealed_historical_end(before, timezone.utc) == date(2026, 12, 6)
    assert budgets.sealed_historical_end(after, timezone.utc) == date(2026, 12, 7)


@pytest.mark.asyncio
@pytest.mark.parametrize("late_day", [date(2026, 12, 7), date(2026, 12, 4)])
async def test_total_budget_refresh_detects_hot_and_sealed_late_usage(
    billing, monkeypatch, late_day
):
    """前天迟到用量仍在热窗口，更早补录依靠历史水位触发重新结算。"""
    monkeypatch.setattr(
        budgets, "utc_now", lambda: datetime(2026, 12, 9, 0, 5, tzinfo=timezone.utc)
    )
    await billing.seed(
        BillingBudget(**_budget(hard_limit_enabled=True, limit_amount="20")),
        _usage("initial"),
    )

    async def admit():
        async with billing.session() as db:
            return await guard.enforce_resource_request(
                db, None, owner_principal_id=ORG, user=billing.contexts["member"].user
            )

    assert await admit() == 50
    await billing.seed(_usage("late", date=late_day, prompt_token_count=2_000_000))
    guard._deadline = 0
    with pytest.raises(ForbiddenException):
        await admit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source", ["direct", "gateway", "gateway-evicted", "gateway-restart"]
)
async def test_inflight_usage_preserves_verified_org_after_revocation(
    billing, monkeypatch, source
):
    """已放行请求保留组织归属，撤销成员后其他请求不得借用回执。"""
    from collections import deque
    from gpustack.api import middlewares
    from gpustack.billing import org_grants
    from gpustack.server import metrics_collector as collector

    user = billing.contexts["member"].user
    model = SimpleNamespace(
        id=125, name="inflight-model", cluster_id=None, categories=[]
    )
    request_id = "req-restart" if source == "gateway-restart" else "req-long"
    headers = {
        "x-organization-id": str(ORG),
        "x-request-id": request_id,
        "x-higress-llm-model": model.name,
        GATEWAY_AUTH_TOKEN_HEADER: "test",
        GATEWAY_DOWNSTREAM_CONN_HEADER: "192.0.2.10:2222",
        "cookie": f"{SESSION_COOKIE_NAME}=session-token",
    }
    req = SimpleNamespace(
        headers=headers,
        state=SimpleNamespace(
            user=user, model=model, model_route_id=121, model_route_name="before"
        ),
    )
    clock = 100.0
    monkeypatch.setattr(org_grants, "monotonic", lambda: clock)
    if source == "gateway-evicted":
        monkeypatch.setattr(org_grants, "_MAX_GRANTS", 2)
    monkeypatch.setattr(envs, "PROXY_TIMEOUT", 1800)
    monkeypatch.setattr(collector, "gateway_metrics_buffer", {})
    monkeypatch.setattr(collector, "gateway_details_buffer", deque())
    monkeypatch.setattr(collector, "async_session", billing.session)
    monkeypatch.setattr(
        collector, "_load_usage_models", AsyncMock(return_value=[model])
    )
    monkeypatch.setattr(
        collector.ModelProvider, "all_by_fields", AsyncMock(return_value=[])
    )
    monkeypatch.setattr(collector.Cluster, "all_by_fields", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        tenant, "_accessible_clusters", AsyncMock(return_value=(set(), set()))
    )
    await billing.seed(
        ModelRoute(
            id=121,
            name="route",
            owner_principal_id=ORG,
            access_policy=AccessPolicyEnum.PUBLIC,
        )
    )

    if source == "direct":
        async with billing.session() as db:
            await guard.authorize_direct_inference(db, req, model.name, user)
    else:
        app = billing.app
        app.include_router(token.router, prefix="/token-auth")
        app.state.jwt_manager = JWTManager(
            secret_key="billing-test-signing-key-for-http"
        )
        app.state.server_config = SimpleNamespace(
            gateway_mode=None, get_derived_gateway_token=lambda: "test"
        )
        monkeypatch.setattr(token, "authenticate_request", AsyncMock(return_value=user))
        monkeypatch.setattr(
            token.ModelRouteService,
            "get_model_auth_info_by_name",
            AsyncMock(return_value=(AccessPolicyEnum.PUBLIC, None)),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            result = await client.get("/token-auth", headers=headers)
            if source == "gateway-evicted":
                for i in range(10):
                    followup = await client.get(
                        "/token-auth", headers={**headers, "x-request-id": f"req-{i}"}
                    )
                    assert followup.status_code == 200
        assert result.status_code == 200
        if source == "gateway-evicted":
            assert not org_grants.has_authorized_org_grant(
                MEMBER, ORG, request_id=request_id
            )
            async with billing.session() as db:
                assert await org_grants.has_persisted_org_grant(
                    db, MEMBER, ORG, request_id
                )

    async with billing.session() as db:
        await db.exec(
            delete(PrincipalMembership).where(
                PrincipalMembership.parent_principal_id == ORG,
                PrincipalMembership.member_principal_id == MEMBER,
            )
        )
        await db.commit()
        fresh = SimpleNamespace(headers=headers, state=SimpleNamespace())
        with pytest.raises(ForbiddenException):
            await guard.authorize_direct_inference(db, fresh, model.name, user)
        with pytest.raises(ForbiddenException):
            await guard.enforce_for_gateway_marker(
                db,
                fresh,
                f"gpustack-{MEMBER}",
                model.name,
                owner_principal_id=ORG,
            )

    if source == "direct":
        clock += org_grants.default_grant_ttl() + 1000
        await middlewares.record_model_usage(
            req,
            SimpleNamespace(prompt_tokens=10, total_tokens=10),
            OperationEnum.CHAT_COMPLETION,
        )
    else:
        clock += envs.PROXY_TIMEOUT
        if source == "gateway-restart":
            org_grants.clear_authorized_org_grants()
            assert not org_grants.has_authorized_org_grant(
                MEMBER, ORG, request_id=request_id
            )
        payload = dict(
            model=model.name,
            model_id=model.id,
            model_route_id=121,
            user_id=MEMBER,
            organization_id=str(ORG),
            input_token=10,
            completed=True,
            operation="chat_completion",
            _verified_consumer_org_id=ORG,
        )
        admitted = collector.ModelUsageMetrics.model_validate(
            {**payload, "request_id": request_id}
        )
        unrelated = collector.ModelUsageMetrics.model_validate(
            {**payload, "request_id": "req-other"}
        )
        assert admitted._verified_consumer_org_id is None
        await collector.accumulate_gateway_metrics([admitted, unrelated])
        assert len(collector.gateway_metrics_buffer) == 2
        assert [
            metric._verified_consumer_org_id
            for metric in collector.gateway_details_buffer
        ] == [ORG, None]
        clock += org_grants.default_grant_ttl()

    await collector.flush_gateway_metrics()
    expected = {ORG} if source == "direct" else {ORG, MEMBER}
    async with billing.session() as db:
        rollups = (await db.exec(select(ModelUsage))).all()
        details = (await db.exec(select(ModelUsageDetails))).all()
        assert {row.consumer_principal_id for row in rollups} == expected
        assert {row.consumer_principal_id for row in details} == expected
        if source == "direct":
            assert details[0].request_id == "req-long"
            assert details[0].model_route_name == "before"


@pytest.mark.parametrize("from_version", ["3", "4"])
@pytest.mark.parametrize("ambiguous_owner", [None, ORG])
def test_migration_backfills_only_unambiguous_route_ids(
    tmp_path, from_version, ambiguous_owner, caplog
):
    """升级按真实平台与组织路由回填，保留歧义规则的空主键。"""
    from gpustack.schemas.principals import PLATFORM_PRINCIPAL_NAME

    url = f"sqlite:///{tmp_path / 'v4-upgrade.db'}"
    ctx = _plugin_context(FastAPI(), url)
    BillingPlugin.migrate(ctx)
    db = create_engine(url)
    try:
        SQLModel.metadata.create_all(
            db, tables=[Principal.__table__, ModelRoute.__table__]
        )
        platform = 80
        with db.begin() as connection:
            connection.execute(
                Principal.__table__.insert(),
                [
                    Principal(
                        id=platform,
                        name=PLATFORM_PRINCIPAL_NAME,
                        kind=PrincipalType.ORG,
                    ).model_dump(exclude_none=True),
                    Principal(id=ORG, name="org", kind=PrincipalType.ORG).model_dump(
                        exclude_none=True
                    ),
                    Principal(
                        id=OTHER_ORG, name="shared", kind=PrincipalType.ORG
                    ).model_dump(exclude_none=True),
                ],
            )
            for route_id, owner, name in [
                (120, OTHER_ORG, "ambiguous"),
                (121, ORG, "ambiguous"),
                (122, ORG, "unique"),
                (123, platform, "platform-route"),
            ]:
                route = ModelRoute(
                    id=route_id,
                    owner_principal_id=owner,
                    name=name,
                    access_policy=AccessPolicyEnum.PUBLIC,
                )
                connection.execute(
                    ModelRoute.__table__.insert().values(
                        **route.model_dump(exclude_none=True)
                    )
                )
            for key in (
                "ambiguous",
                "unique",
                "org/ambiguous",
                "121",
                "platform-route",
                "missing",
            ):
                rule = BillingCostAllocation(
                    name=key,
                    project_id=1,
                    owner_principal_id=ambiguous_owner if key == "ambiguous" else ORG,
                    scope_value=key,
                    scope_type="model_route",
                    allocation_percent=Decimal("10"),
                )
                connection.execute(
                    BillingCostAllocation.__table__.insert().values(
                        **rule.model_dump(exclude_none=True)
                    )
                )
            connection.execute(
                text("UPDATE billing_schema_versions SET version = :version"),
                {"version": from_version},
            )
            ambiguous_id = connection.execute(
                text(
                    "SELECT id FROM billing_cost_allocations WHERE scope_value = 'ambiguous'"
                )
            ).scalar_one()
        with pytest.raises(RuntimeError, match=rf"ambiguous enabled.*{ambiguous_id}"):
            BillingPlugin.migrate(ctx)
        with db.begin() as connection:
            assert connection.execute(
                text("SELECT version FROM billing_schema_versions")
            ).scalars().all() == [from_version]
            assert (
                connection.execute(
                    text(
                        "SELECT count(*) FROM billing_cost_allocations "
                        "WHERE model_route_id IS NOT NULL"
                    )
                ).scalar_one()
                == 0
            )
            connection.execute(
                text(
                    "UPDATE billing_cost_allocations SET enabled = FALSE "
                    "WHERE scope_value = 'ambiguous'"
                )
            )
        BillingPlugin.migrate(ctx)
        assert "scope_value='missing' owner_principal_id=10" in caplog.text
        BillingPlugin.migrate(ctx)
        with db.connect() as connection:
            rows = connection.execute(
                text("SELECT scope_value, model_route_id FROM billing_cost_allocations")
            )
            assert {key: route_id for key, route_id in rows} == {
                "ambiguous": None,
                "unique": 122,
                "org/ambiguous": 121,
                "121": 121,
                "platform-route": 123,
                "missing": None,
            }
        with db.begin() as connection:
            connection.execute(
                text("DELETE FROM billing_schema_versions WHERE version = '5'")
            )
            connection.execute(
                text(
                    "UPDATE billing_cost_allocations SET model_route_id = NULL, "
                    "allocation_percent = 60 WHERE scope_value IN ('121', 'org/ambiguous')"
                )
            )
        with pytest.raises(RuntimeError, match="Route allocations exceed 100%"):
            BillingPlugin.migrate(ctx)
    finally:
        db.dispose()


@pytest.mark.asyncio
async def test_route_allocation_history_uses_unique_bound_name(billing):
    """有路由 ID 时严格按 ID 分摊，无 ID 历史行可回退到唯一名称。"""
    from gpustack.billing.engine import shares

    await billing.seed(
        BillingProject(id=1, code="qwen", name="Qwen", owner_principal_id=ORG),
        BillingProject(id=2, code="legacy", name="Legacy", owner_principal_id=ORG),
        BillingCostAllocation(
            id=1,
            name="bound",
            project_id=1,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="qwen",
            model_route_id=10,
            allocation_percent=Decimal("60"),
        ),
        BillingCostAllocation(
            id=2,
            name="unbound",
            project_id=2,
            owner_principal_id=ORG,
            scope_type="model_route",
            scope_value="qwen",
            enabled=False,
            allocation_percent=Decimal("50"),
            priority=999,
        ),
    )
    fact = dict(
        organization=ORG,
        model="qwen",
        resource_category="llm_token",
        route_allocation_keys=("qwen",),
    )

    async def allocation(route_id):
        async with billing.session() as session:
            return [
                (project, pct)
                for project, _, pct in await shares(
                    session, [{**fact, "model_route_id": route_id}]
                )
            ]

    assert await allocation(10) == [(1, 60), (None, 40)]
    assert await allocation(None) == [(1, 60), (None, 40)]
    async with billing.session() as session:
        rule = await session.get(BillingCostAllocation, 2)
        rule.enabled = True
        await session.commit()
    assert await allocation(10) == [(1, 60), (None, 40)]
    assert await allocation(None) == [(None, 100)]
    async with billing.session() as session:
        rule = await session.get(BillingCostAllocation, 2)
        rule.model_route_id = 11
        rule.allocation_percent = Decimal("20")
        await session.commit()
    assert await allocation(None) == [(None, 100)]


@pytest.mark.asyncio
async def test_sealed_budget_detects_equal_total_consumer_swap(billing, monkeypatch):
    """全局 Token 总量不变时，组织重归属仍会失效历史预算缓存。"""
    from sqlalchemy import case, update

    monkeypatch.setattr(
        budgets, "utc_now", lambda: datetime(2026, 12, 9, 0, 5, tzinfo=timezone.utc)
    )
    await billing.seed(
        BillingBudget(**_budget(hard_limit_enabled=True, limit_amount="20")),
        _usage("model", date=date(2026, 12, 4), consumer_principal_id=ORG),
        _usage(
            "model",
            date=date(2026, 12, 4),
            consumer_principal_id=OTHER_ORG,
            prompt_token_count=3_000_000,
        ),
    )

    async def admit():
        async with billing.session() as session:
            return await guard.enforce_resource_request(
                session,
                None,
                owner_principal_id=ORG,
                user=billing.contexts["member"].user,
            )

    assert await admit() == 50
    async with billing.session() as session:
        await session.exec(
            update(ModelUsage).values(
                consumer_principal_id=case(
                    (ModelUsage.consumer_principal_id == ORG, OTHER_ORG), else_=ORG
                )
            )
        )
        await session.commit()
    guard._deadline = 0
    with pytest.raises(ForbiddenException):
        await admit()


@pytest.mark.asyncio
async def test_historical_watermark_covers_model_and_route_changes(billing):
    """等量的模型名或路由主键修正均能改变已封存历史摘要。"""
    from sqlalchemy import update
    from gpustack.billing.engine import historical_usage_watermark

    sealed = date(2026, 12, 6)
    await billing.seed(_usage("original", date=sealed, model_route_id=10))
    async with billing.session() as session:
        initial = await historical_usage_watermark(session, sealed, timezone.utc)
        await session.exec(update(ModelUsage).values(model_route_id=11))
        by_route = await historical_usage_watermark(session, sealed, timezone.utc)
        await session.exec(update(ModelUsage).values(model_name="corrected"))
        by_name = await historical_usage_watermark(session, sealed, timezone.utc)
        assert len({initial, by_route, by_name}) == 3


def test_billing_ddl_and_watermark_compile_across_database_dialects():
    """十张计费表及索引、历史水位查询均能在三种数据库方言编译。"""
    from sqlalchemy.dialects import mysql, postgresql, sqlite
    from sqlalchemy.schema import CreateIndex, CreateTable
    from gpustack.billing.engine import _historical_usage_queries

    for dialect in (postgresql.dialect(), mysql.dialect(), sqlite.dialect()):
        assert len(BILLING_METADATA.tables) == 10
        for table in BILLING_METADATA.sorted_tables:
            assert str(CreateTable(table).compile(dialect=dialect))
            for index in table.indexes:
                assert str(CreateIndex(index).compile(dialect=dialect))
        queries = list(_historical_usage_queries(date(2026, 12, 6), timezone.utc))
        assert len(queries) == 5
        for name, query in queries:
            sql = str(query.compile(dialect=dialect))
            if name == ModelUsage.__tablename__:
                assert "ORDER BY model_usages.id ASC" in sql
                assert "GROUP BY" not in sql
            else:
                assert ("GROUP BY" in sql) == (not name.endswith(":min_date"))


@pytest.mark.asyncio
async def test_durable_org_grant_expires_and_is_purged(billing, monkeypatch):
    """过期回执不可查询，清理任务只删除过期请求。"""
    from datetime import timedelta
    from gpustack.billing import org_grants

    now = datetime(2026, 12, 9, tzinfo=timezone.utc)
    monkeypatch.setattr(org_grants, "utc_now", lambda: now)
    async with billing.session() as writer:
        await org_grants.persist_authorized_org_grant(
            writer, MEMBER, ORG, "grant-short", ttl=5
        )
        await org_grants.persist_authorized_org_grant(
            writer, MEMBER, ORG, "grant-short", ttl=5
        )
        await org_grants.persist_authorized_org_grant(
            writer, MEMBER, ORG, "grant-long", ttl=60
        )
        with pytest.raises(ForbiddenException) as conflict:
            await org_grants.persist_authorized_org_grant(
                writer, MEMBER, OTHER_ORG, "grant-long", ttl=60
            )
        assert "different billing identity" in conflict.value.message
    async with billing.session() as reader:
        assert await org_grants.has_persisted_org_grant(
            reader, MEMBER, ORG, "grant-short"
        )
        assert not await org_grants.has_persisted_org_grant(
            reader, OWNER, ORG, "grant-short"
        )
        assert not await org_grants.has_persisted_org_grant(
            reader, MEMBER, OTHER_ORG, "grant-short"
        )
        now += timedelta(seconds=5)
        assert not await org_grants.has_persisted_org_grant(
            reader, MEMBER, ORG, "grant-short"
        )
        await org_grants.purge_expired_org_grants(reader)
        assert (await reader.exec(select(BillingRequestOrgGrant.request_id))).all() == [
            "grant-long"
        ]


@pytest.mark.asyncio
async def test_org_grant_missing_table_leaves_outer_transaction_usable(tmp_path):
    """核心测试库缺少插件表时只回滚保存点，外层事务仍可用。"""
    from gpustack.billing import org_grants

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'core-only.db'}")
    try:
        async with AsyncSession(engine) as session:
            await session.exec(text("CREATE TABLE keep (id INTEGER)"))
            await session.exec(text("INSERT INTO keep VALUES (1)"))
            await org_grants.persist_authorized_org_grant(
                session, MEMBER, ORG, "core-only"
            )
            assert not await org_grants.has_persisted_org_grant(
                session, MEMBER, ORG, "core-only"
            )
            await org_grants.purge_expired_org_grants(session)
            assert (await session.exec(text("SELECT id FROM keep"))).all() == [(1,)]
    finally:
        await engine.dispose()
        org_grants.clear_authorized_org_grants()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner, policy",
    [
        (None, AccessPolicyEnum.PUBLIC),
        (ORG, AccessPolicyEnum.PUBLIC),
        (ORG, AccessPolicyEnum.AUTHED),
        (ORG, AccessPolicyEnum.ALLOWED_PRINCIPALS),
    ],
)
async def test_route_migration_backfills_shared_nonplatform_route(
    billing, owner, policy, monkeypatch
):
    """全局与组织裸名规则均能绑定其可见的跨组织路由，计费和预算沿用绑定。"""
    monkeypatch.setattr(
        budgets, "utc_now", lambda: datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
    )
    await billing.seed(
        ModelRoute(
            id=151, name="paid", owner_principal_id=OTHER_ORG, access_policy=policy
        ),
        BillingProject(id=1, code="paid", name="Paid", owner_principal_id=owner),
        BillingCostAllocation(
            id=1,
            name="paid",
            project_id=1,
            owner_principal_id=owner,
            scope_type="model_route",
            scope_value="paid",
            allocation_percent=Decimal("100"),
        ),
        BillingBudget(
            **_budget(
                scope_type="project",
                scope_id=1,
                owner_principal_id=owner,
                hard_limit_enabled=True,
                limit_amount="5",
            )
        ),
        _usage("base", model_route_id=151, model_route_name="paid"),
    )
    if policy == AccessPolicyEnum.ALLOWED_PRINCIPALS:
        await billing.seed(ModelRoutePrincipalLink(route_id=151, principal_id=ORG))
    async with billing.session() as db:
        url = db.bind.url.render_as_string(hide_password=False)
    BillingPlugin.migrate(_plugin_context(FastAPI(), url))
    report = await billing.request("POST", "/chargeback", json=_report())
    assert report.json()["allocated_cost"] == 10
    async with billing.session() as db:
        assert (await db.get(BillingCostAllocation, 1)).model_route_id == 151
        with pytest.raises(ForbiddenException) as denied:
            await guard.enforce_resource_request(
                db,
                None,
                model_name="other-org/paid",
                owner_principal_id=ORG,
                user=billing.contexts["member"].user,
            )
        assert "Billing budget exceeded" in denied.value.message


@pytest.mark.asyncio
async def test_history_watermark_after_equal_total_hot_overlap_update(
    billing, monkeypatch
):
    """有效归档优先总量发生变化时，已缓存守卫和新守卫都拒绝超额请求。"""
    from sqlalchemy import case, update

    monkeypatch.setattr(
        budgets, "utc_now", lambda: datetime(2026, 12, 9, 0, 5, tzinfo=timezone.utc)
    )
    when = datetime(2026, 12, 4, tzinfo=timezone.utc)
    await billing.seed(
        _meter(MeteredUsageArchive, 1, "gpu_instance", when, 10),
        _meter(MeteredUsage, 1, "gpu_instance", when, 10),
        _meter(MeteredUsage, 2, "gpu_instance", when, 10),
        BillingBudget(**_budget(hard_limit_enabled=True, limit_amount="25")),
    )
    await billing.request("PUT", "/settings", json={"default_gpu_hour_price": "3600"})

    async def admit(budget_guard):
        async with billing.session() as db:
            return await budget_guard.enforce_resource_request(
                db,
                None,
                owner_principal_id=ORG,
                resource_category="gpu_instance",
                user=billing.contexts["member"].user,
            )

    assert await admit(guard) == 80
    async with billing.session() as db:
        await db.exec(
            update(MeteredUsage).values(
                quantity=case((MeteredUsage.id == 1, 0), else_=20),
            )
        )
        await db.commit()
    guard._deadline = 0
    for budget_guard in (guard, budgets.BudgetGuard()):
        with pytest.raises(ForbiddenException):
            await admit(budget_guard)
        assert list(budget_guard._spend_ratios.values()) == [Decimal("120")]


@pytest.mark.asyncio
async def test_cross_org_gateway_and_marker_require_request_id(billing, monkeypatch):
    """跨组织网关必须持久关联请求，个人域及密钥请求可省略标识。"""
    app = billing.app
    app.include_router(token.router, prefix="/token-auth")
    app.state.jwt_manager = JWTManager(secret_key="billing-test-signing-key-for-http")
    app.state.server_config = SimpleNamespace(
        gateway_mode=None, get_derived_gateway_token=lambda: "test"
    )
    user = billing.contexts["member"].user
    async with billing.session() as db:
        key = await db.get(ApiKey, 100)

    async def authenticate(request, **kwargs):
        if request.headers.get("authorization"):
            request.state.api_key = key
        return user

    monkeypatch.setattr(token, "authenticate_request", authenticate)
    monkeypatch.setattr(
        token.ModelRouteService,
        "get_model_auth_info_by_name",
        AsyncMock(return_value=(AccessPolicyEnum.PUBLIC, None)),
    )
    monkeypatch.setattr(
        tenant, "_accessible_clusters", AsyncMock(return_value=(set(), set()))
    )
    base = {
        GATEWAY_AUTH_TOKEN_HEADER: "test",
        GATEWAY_DOWNSTREAM_CONN_HEADER: "192.0.2.1:2222",
        "x-higress-llm-model": "model",
    }
    org = {**base, "x-organization-id": str(ORG)}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        valid = await client.get(
            "/token-auth", headers={**org, "x-request-id": " request "}
        )
        assert valid.status_code == 200
        marker = valid.headers[AUTH_CACHE_HEADER]
        for extra in ({}, {"x-request-id": " "}, {"x-request-id": "a" * 256}):
            for cached in ({}, {AUTH_CACHE_HEADER: marker}):
                result = await client.get(
                    "/token-auth", headers={**org, **extra, **cached}
                )
                assert result.status_code == 403
                assert "Valid x-request-id is required" in result.text
        for headers in (
            base,
            {**base, "x-organization-id": str(MEMBER)},
            {**org, "authorization": "Bearer unit-test"},
        ):
            assert (await client.get("/token-auth", headers=headers)).status_code == 200
    async with billing.session() as db:
        assert (await db.exec(select(BillingRequestOrgGrant.request_id))).all() == [
            "request"
        ]


@pytest.mark.asyncio
async def test_sealed_budget_detects_per_request_pricing_order_change(
    billing, monkeypatch
):
    """同键汇总行交换历史路由名后，按次计费和预算缓存均按新顺序结算。"""
    from sqlalchemy import case, update
    from gpustack.billing.engine import historical_usage_watermark, usage_key

    now = datetime(2026, 12, 9, 0, 5, tzinfo=timezone.utc)
    monkeypatch.setattr(budgets, "utc_now", lambda: now)
    sealed = budgets.sealed_historical_end(now, timezone.utc)
    dimensions = dict(
        date=sealed,
        user_id=MEMBER,
        consumer_principal_id=ORG,
        model_route_id=42,
        model_id=7,
        operation=OperationEnum.IMAGE_GENERATION,
        prompt_token_count=0,
        completion_token_count=0,
    )
    cheap = _usage("image", id=1, model_route_name="cheap", **dimensions)
    expensive = _usage("image", id=2, model_route_name="expensive", **dimensions)
    completed = ModelUsageDetails(
        id=1,
        model_name="image",
        completed=True,
        completed_at=datetime.combine(sealed, datetime.min.time(), timezone.utc),
        **dimensions,
    )
    assert usage_key(cheap) == usage_key(expensive) == usage_key(completed)
    await billing.seed(
        cheap,
        expensive,
        completed,
        _rule("cheap", "cheap", per_request_price=Decimal("10")),
        _rule("expensive", "expensive", per_request_price=Decimal("30")),
        BillingBudget(**_budget(hard_limit_enabled=True, limit_amount="20")),
    )

    async def admit(budget_guard):
        async with billing.session() as db:
            return await budget_guard.enforce_resource_request(
                db,
                None,
                owner_principal_id=ORG,
                user=billing.contexts["member"].user,
            )

    assert await admit(guard) == 50
    async with billing.session() as db:
        initial = await historical_usage_watermark(db, sealed, timezone.utc)
        await db.exec(
            update(ModelUsage)
            .where(ModelUsage.id.in_((1, 2)))
            .values(
                model_route_name=case((ModelUsage.id == 1, "expensive"), else_="cheap")
            )
        )
        await db.commit()
        assert await historical_usage_watermark(db, sealed, timezone.utc) != initial

    guard._deadline = 0
    for budget_guard in (guard, budgets.BudgetGuard()):
        with pytest.raises(ForbiddenException) as denied:
            await admit(budget_guard)
        assert denied.value.message == "Billing budget exceeded"
        assert list(budget_guard._spend_ratios.values()) == [Decimal("150")]


def test_detail_operation_cast_avoids_enum_bind_and_normalizes_variants():
    """明细表的 VARCHAR operation 在三方言不触发枚举绑定且统一规范大小写拼写。"""
    from sqlalchemy.dialects import mysql, postgresql, sqlite
    from gpustack.billing.engine import (
        DETAIL_UNION_COLUMNS,
        _build_fact_query,
        _detail_history_watermark,
        normalize_operation,
    )
    from gpustack.billing.schemas import Report

    assert normalize_operation(None) is None
    assert normalize_operation(OperationEnum.IMAGE_GENERATION) == "image_generation"
    assert normalize_operation("IMAGE_GENERATION") == "image_generation"
    assert normalize_operation("audio_speech") == "audio_speech"
    assert normalize_operation("AUDIO_TRANSCRIPTION") == "audio_transcription"
    assert (
        normalize_operation(OperationEnum.AUDIO_TRANSCRIPTION) == "audio_transcription"
    )
    assert normalize_operation("audit_transcription") == "audio_transcription"

    watermark_query = _detail_history_watermark(
        date(2026, 12, 6), datetime(2026, 12, 7, tzinfo=timezone.utc)
    )
    report = Report(
        start_date=date(2026, 12, 1),
        end_date=date(2026, 12, 7),
    )
    fact_query = _build_fact_query(
        ModelUsageDetails,
        report,
        None,
        timezone.utc,
        {},
        DETAIL_UNION_COLUMNS,
    )
    for dialect in (postgresql.dialect(), mysql.dialect(), sqlite.dialect()):
        watermark_sql = str(
            watermark_query.compile(
                dialect=dialect, compile_kwargs={"literal_binds": True}
            )
        )
        assert "operationenum" not in watermark_sql.lower()
        assert "cast(" in watermark_sql.lower()
        assert "image_generation" in watermark_sql
        assert "AUDIO_TRANSCRIPTION" in watermark_sql
        fact_sql = str(fact_query.compile(dialect=dialect))
        assert "cast(" in fact_sql.lower()
        assert "as operation" in fact_sql.lower()
        assert "operationenum" not in fact_sql.lower()
