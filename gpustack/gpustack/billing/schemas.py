"""企业级计费独立数据库模型与 API 请求数据结构定义。"""

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    BigInteger,
    Column,
    JSON,
    MetaData,
    Numeric,
    Text,
    UniqueConstraint,
)
from sqlmodel import Field, SQLModel

from gpustack.schemas.common import UTCDateTime


def utc_now() -> datetime:
    """返回带 UTC 时区信息的当前时间戳。"""
    return datetime.now(timezone.utc)


# 使用独立 MetaData 隔离计费表，避免污染核心 SQLModel.metadata 与 Alembic 版本管理。
BILLING_METADATA = MetaData()


class BillingSQLModel(SQLModel):
    """绑定到独立计费元数据的 SQLModel 基类。"""

    metadata = BILLING_METADATA


class BillingRequestOrgGrant(BillingSQLModel, table=True):
    """保存网关跨组织请求的已验证消费归属。"""

    __tablename__ = "billing_request_org_grants"

    request_id: str = Field(primary_key=True, max_length=255)
    user_id: int = Field(index=True)
    org_id: int = Field(index=True)
    expires_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, index=True)
    )


class BillingSchemaVersion(BillingSQLModel, table=True):
    """计费插件独立数据库结构版本号记录表。"""

    __tablename__ = "billing_schema_versions"
    version: str = Field(primary_key=True, max_length=32)
    applied_at: datetime = Field(
        default_factory=utc_now, sa_column=Column(UTCDateTime(), nullable=False)
    )


class BillingSettings(BillingSQLModel, table=True):
    """全局计费配置表（固定单行 id=1，存储默认币种、汇率、兜底单价及税率）。"""

    __tablename__ = "billing_settings"
    id: int = Field(default=1, primary_key=True)
    currency: str = Field(default="CNY", max_length=8)
    currency_symbol: str = Field(default="¥", max_length=8)
    usd_to_cny_rate: Decimal = Field(
        default=Decimal("7.2"), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    token_unit_size: int = Field(default=1000000)
    gateway_sync_required_gen: int = Field(default=0)
    gateway_sync_applied_gen: int = Field(default=0)
    gateway_activation_gate_gen: int = Field(default=0)
    config_version: int = Field(default=1)
    default_input_price_per_1m: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    default_cached_input_price_per_1m: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    default_output_price_per_1m: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    default_gpu_hour_price: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    default_cpu_unit_hour_price: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    default_storage_gb_day_price: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    invoice_prefix: str = Field(default="INV", max_length=32)
    invoice_tax_rate: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(10, 6), nullable=False)
    )
    allow_unpriced_fallback: bool = Field(default=True)
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )
    updated_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, onupdate=utc_now),
        default_factory=utc_now,
    )


class BillingPricingRule(BillingSQLModel, table=True):
    """模型 Token 与算力/存储资源的分层定价规则表。"""

    __tablename__ = "billing_pricing_rules"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=128)
    resource_category: str = Field(max_length=32)
    match_key: str = Field(max_length=255)
    model_route_id: Optional[int] = Field(default=None, index=True)
    operation: Optional[str] = Field(default=None, max_length=64)
    currency: str = Field(default="CNY", max_length=8)
    input_price_per_1m: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    cached_input_price_per_1m: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    output_price_per_1m: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    per_request_price: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    unit_price: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    priority: int = Field(default=100)
    enabled: bool = Field(default=True)
    effective_from: Optional[datetime] = Field(
        default=None, sa_column=Column(UTCDateTime(), nullable=True)
    )
    effective_to: Optional[datetime] = Field(
        default=None, sa_column=Column(UTCDateTime(), nullable=True)
    )
    description: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )
    updated_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, onupdate=utc_now),
        default_factory=utc_now,
    )


class BillingProject(BillingSQLModel, table=True):
    """成本中心与团队归属项目表。"""

    __tablename__ = "billing_projects"
    id: Optional[int] = Field(default=None, primary_key=True)
    code: str = Field(max_length=64, unique=True)
    name: str = Field(max_length=128)
    cost_center: Optional[str] = Field(default=None, max_length=128)
    owner_principal_id: Optional[int] = Field(default=None, index=True)
    lead_user_id: Optional[int] = Field(default=None, index=True)
    lead_user_name: Optional[str] = Field(default=None, max_length=128)
    status: str = Field(default="active", max_length=32)
    description: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )
    updated_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, onupdate=utc_now),
        default_factory=utc_now,
    )


class BillingCostAllocation(BillingSQLModel, table=True):
    """资源消费到计费项目的百分比分摊规则表。"""

    __tablename__ = "billing_cost_allocations"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=128)
    project_id: int = Field(index=True)
    owner_principal_id: Optional[int] = Field(default=None, index=True)
    scope_type: str = Field(max_length=32)
    scope_value: str = Field(max_length=255)
    model_route_id: Optional[int] = Field(default=None, index=True)
    scope_label: Optional[str] = Field(default=None, max_length=255)
    allocation_percent: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(7, 4), nullable=False)
    )
    priority: int = Field(default=100)
    enabled: bool = Field(default=True)
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )
    updated_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, onupdate=utc_now),
        default_factory=utc_now,
    )


class BillingBudget(BillingSQLModel, table=True):
    """多作用域消费预算、告警阈值及硬拦截策略表。"""

    __tablename__ = "billing_budgets"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(max_length=128)
    scope_type: str = Field(max_length=32)
    scope_id: Optional[int] = Field(default=None, index=True)
    scope_label: Optional[str] = Field(default=None, max_length=255)
    owner_principal_id: Optional[int] = Field(default=None, index=True)
    period_type: str = Field(max_length=32)
    limit_amount: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    currency: str = Field(default="CNY", max_length=8)
    alert_thresholds: List[int] = Field(
        sa_column=Column(JSON, nullable=False), default_factory=lambda: [50, 80, 100]
    )
    hard_limit_enabled: bool = Field(default=False)
    webhook_url: Optional[str] = Field(default=None, max_length=512)
    enabled: bool = Field(default=True)
    target_version: int = Field(default=1)
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )
    updated_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, onupdate=utc_now),
        default_factory=utc_now,
    )


class BillingBudgetAlert(BillingSQLModel, table=True):
    """预算触发告警与 Webhook 投递状态去重记录表。"""

    __tablename__ = "billing_budget_alerts"
    __table_args__ = (
        UniqueConstraint(
            "budget_id",
            "budget_target_version",
            "period_key",
            "threshold_percent",
            name="uix_billing_budget_alert_once",
        ),
    )
    id: Optional[int] = Field(default=None, primary_key=True)
    budget_id: int = Field(index=True)
    budget_target_version: int = Field(default=1)
    scope_type: str = Field(default="platform", max_length=32)
    scope_id: Optional[int] = Field(default=None, index=True)
    budget_name: str = Field(max_length=128)
    owner_principal_id: Optional[int] = Field(default=None, index=True)
    period_key: str = Field(max_length=32)
    threshold_percent: int
    current_spend: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    limit_amount: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    currency: str = Field(default="CNY", max_length=8)
    status: str = Field(default="triggered", max_length=32)
    webhook_status: str = Field(default="none", max_length=32)
    webhook_error: Optional[str] = Field(
        default=None, sa_column=Column(Text, nullable=True)
    )
    acknowledged_by: Optional[int] = Field(default=None)
    acknowledged_at: Optional[datetime] = Field(
        default=None, sa_column=Column(UTCDateTime(), nullable=True)
    )
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )


class BillingInvoice(BillingSQLModel, table=True):
    """不可变周期账单快照主表。"""

    __tablename__ = "billing_invoices"
    id: Optional[int] = Field(default=None, primary_key=True)
    invoice_no: str = Field(max_length=64, unique=True)
    idempotency_key: Optional[str] = Field(default=None, max_length=128, unique=True)
    idempotency_fingerprint: Optional[str] = Field(default=None, max_length=64)
    period_start: date
    period_end: date
    scope_type: str = Field(max_length=32)
    scope_id: Optional[int] = Field(default=None, index=True)
    scope_name: str = Field(max_length=255)
    owner_principal_id: Optional[int] = Field(default=None, index=True)
    currency: str = Field(default="CNY", max_length=8)
    subtotal_amount: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    tax_rate: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(10, 6), nullable=False)
    )
    tax_amount: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    total_amount: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    status: str = Field(default="draft", max_length=32)
    notes: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    issued_at: Optional[datetime] = Field(
        default=None, sa_column=Column(UTCDateTime(), nullable=True)
    )
    paid_at: Optional[datetime] = Field(
        default=None, sa_column=Column(UTCDateTime(), nullable=True)
    )
    created_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False), default_factory=utc_now
    )
    updated_at: datetime = Field(
        sa_column=Column(UTCDateTime(), nullable=False, onupdate=utc_now),
        default_factory=utc_now,
    )


class BillingInvoiceItem(BillingSQLModel, table=True):
    """账单冻结明细行表，保存生成时的单价、用量及维度快照。"""

    __tablename__ = "billing_invoice_items"
    id: Optional[int] = Field(default=None, primary_key=True)
    invoice_id: int = Field(index=True)
    resource_category: str = Field(max_length=32)
    item_name: str = Field(max_length=255)
    dimension_info: Optional[dict] = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    input_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    cached_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    output_tokens: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    request_count: int = Field(default=0, sa_column=Column(BigInteger, nullable=False))
    quantity: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    unit: str = Field(max_length=32)
    unit_price: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )
    amount: Decimal = Field(
        default=Decimal(0), sa_column=Column(Numeric(20, 8), nullable=False)
    )


class Filters(SQLModel):
    """计费汇总与明细查询的通用多维筛选条件。"""

    organization_ids: List[int] = Field(default_factory=list)
    user_ids: List[int] = Field(default_factory=list)
    model_names: List[str] = Field(default_factory=list)
    api_key_ids: List[int] = Field(default_factory=list)
    project_ids: List[int] = Field(default_factory=list)
    resource_categories: List[str] = Field(default_factory=list)


class Report(SQLModel):
    """计费报表、明细分组与分摊查询请求参数模型。"""

    start_date: date
    end_date: date
    filters: Filters = Field(default_factory=Filters)
    scope: str = "all"
    group_by: str = "model"
    order_by: str = "total_cost"
    descending: bool = True
    page: int = Field(1, ge=1)
    perPage: int = Field(20, ge=1, le=1000)
    project_ids: List[int] = Field(default_factory=list)


class InvoiceRequest(SQLModel):
    """生成周期账单快照的请求参数模型。"""

    period_start: date
    period_end: date
    scope_type: str
    scope_id: Optional[int] = None
    tax_rate: Optional[Decimal] = Field(default=None, ge=0, le=1)
    idempotency_key: Optional[str] = Field(default=None, min_length=1, max_length=128)
    notes: Optional[str] = None
