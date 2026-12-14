# GPUStack Enterprise Billing Monorepo

基于 GPUStack 官方 `v2.3.1` 打造的**企业级计费（Enterprise Billing）**前后端一体化仓库。

## 目录结构

| 目录 / 文件 | 说明 | 基线版本 |
| :--- | :--- | :--- |
| `gpustack/` | GPUStack 后端源码与计费扩展插件（`gpustack/billing/`） | `v2.3.1` (`458030e`) |
| `gpustack-ui/` | GPUStack 前端源码与计费控制台（`src/pages/billing/`） | `v2.3.1` (`05c56d8`) |
| `BILLING_CONTRACT.md` | 前后端企业级计费共享契约（v2.8 定版） | — |

## 核心计费能力

- **插件化低侵入隔离**：后端通过 `gpustack.extension.Plugin`（`pyproject.toml` 注册 `gpustack.plugins` 入口）挂载 `/v2/billing` 路由，并采用独立 `BILLING_METADATA`，不修改核心 `SQLModel.metadata` 与 `alembic_version`，支持零冲突回滚官方 `v2.3.1`。
- **多币种与高精度计量计费**：全链路使用 `Numeric(20, 8)` / `Decimal` 与前端 `BigInt` 字符串精度计算；默认人民币 `CNY (¥)` 并支持切换 `USD ($)`，覆盖 Token（每百万 Tokens）、算力与存储用量定价。
- **项目分摊与组织级多租户**：支持服务端分页检索项目、按比例分摊、跨组织网关请求归属持久化（`billing_request_org_grants`）及跨租户隔离。
- **硬/软预算与网关联动**：支持个人、项目及组织维度预算管理与 Webhook 告警（SSRF 防护），硬预算通过两阶段门禁与 Higress Envoy `/config_dump` fail-closed 确认联动阻断。
- **账单结算与多语言支持**：支持月度/自定义账期幂等出账、UTF-8 BOM 防公式注入 CSV 导出，以及 `zh-CN` / `en-US` / `ja-JP` / `ru-RU` / `tr-TR` 五语国际化词典。

## 本地构建与测试

### 后端测试

```bash
cd gpustack
uv run pytest tests/billing/test_billing.py
```

### 前端构建与测试

```bash
cd gpustack-ui
pnpm install
pnpm test src/pages/billing src/pages/usage/summary-tab/__tests__/plugin-filters.test.mts
pnpm run check:locales
pnpm run build
```

前端构建完成后，将 `gpustack-ui/dist/` 产物同步部署至后端静态目录 `gpustack/gpustack/ui/` 即可一体化运行。详细接口与架构约定见 [BILLING_CONTRACT.md](./BILLING_CONTRACT.md)。
