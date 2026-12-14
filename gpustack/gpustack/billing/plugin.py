"""企业级计费插件入口：迁移隔离、路由直挂、定时巡检及认证后消费拦截钩子。"""

import asyncio
import logging

from fastapi import Depends
from sqlmodel import select

from gpustack.api.auth import get_current_user, management_scope
from gpustack.billing.budgets import evaluate, guard
from gpustack.billing.migrations import run_billing_migrations
from gpustack.billing.org_grants import purge_expired_org_grants
from gpustack.billing.routes import reject_system_principal, router
from gpustack.billing.schemas import BillingBudget
from gpustack.extension import Plugin
from gpustack.server.db import async_session

logger = logging.getLogger(__name__)


async def monitor():
    """在 Leader 节点每 60 秒轮询评估启用预算并触发告警通知。"""
    while True:
        try:
            async with async_session() as session:
                await purge_expired_org_grants(session)
                budgets = (
                    await session.exec(
                        select(BillingBudget).where(BillingBudget.enabled)
                    )
                ).all()
                await evaluate(session, budgets)
        except Exception:
            logger.exception("Billing budget evaluation failed")
        await asyncio.sleep(60)


class BillingPlugin(Plugin):
    """GPUStack 企业级计费静态插件实现。"""

    @classmethod
    def migrate(cls, ctx):
        """执行独立的计费表结构迁移与初始化。"""
        run_billing_migrations(ctx.cfg.get_database_url())

    @classmethod
    def setup(cls, ctx):
        """将受人类管理作用域保护的计费路由直接挂载到 FastAPI 应用。"""
        from gpustack.server.gateway_auth_reconciler import (
            enable_billing_permanent_gate,
        )

        enable_billing_permanent_gate()
        ctx.app.include_router(
            router,
            prefix="/v2/billing",
            dependencies=[
                Depends(get_current_user),
                Depends(management_scope),
                Depends(reject_system_principal),
            ],
            tags=["Billing"],
        )

    @classmethod
    def leader_async_tasks(cls, ctx):
        """注册由 Leader 节点运行的预算评估后台任务。"""
        return [monitor()]

    @classmethod
    async def on_authenticated(cls, ctx, request, session, error):
        """在推理与资源创建消费路径上执行硬预算前置拦截，放行管理接口。"""
        if error is not None or getattr(request.state, "user", None) is None:
            return
        path = request.url.path.rstrip("/")
        if request.method == "GET" and path in ("/v1/models", "/v1-openai/models"):
            return
        if not (
            path == "/token-auth"
            or path.startswith(("/v1/", "/v1-openai/"))
            or (path == "/v2/gpu-instances" and request.method == "POST")
        ):
            return
        model = request.headers.get("x-higress-llm-model")
        if path.startswith(("/v1/", "/v1-openai/")):
            request.state.billing_budget_ratio = await guard.enforce_resource_request(
                session, request, exact=False
            )
        elif path == "/v2/gpu-instances":
            # 创建时的目标组织由资源路由判定。
            await guard.enforce_resource_request(
                session, request, user=None, api_key=None, owner_principal_id=None
            )
        else:
            request.state.billing_budget_ratio = await guard.enforce_resource_request(
                session, request, model_name=model
            )
