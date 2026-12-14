# GPUStack v2.3.1 企业级计费（Billing）二开前后端共享契约（v2.8 定版，已采纳 GPT-6.2-Sol 第九阶段审查意见，收口 #12 按次日汇总逐行 ID 顺序水位）

本文档是 `gpustack` 后端二开、`gpustack-ui` 前端二开以及 `GPT-6.2-Sol` 第十阶段全量复审的唯一技术事实基准。所有前后端接口路径、字段命名、数据库表结构、权限边界、计费公式与安全防线必须严格以本 v2.8 定版契约为准。

---

## 一、强制规范（必须无条件遵守）

1. **语言与注释规范**：
   - 所有新增与修改的 Python、TypeScript/TSX 代码注释（行内注释、模块/函数 Docstring）**必须使用简体中文**。
   - 前端页面可见文案严禁硬编码中文或英文，必须统一使用 `intl.formatMessage({ id: '...' })`，同步维护 `zh-CN`、`en-US`、`ja-JP`、`ru-RU`、`tr-TR` 五套词典 `src/locales/<lang>/billing.ts` 并确认已被 `src/locales/{en-US,zh-CN}.ts` 与 `src/locales/load-messages.ts` 正常加载，通过 `pnpm run check:locales` 校验。
2. **源码路径与插件化隔离（不污染核心 `SQLModel.metadata` 与 `alembic_version`）**：
   - 后端代码仓：`gpustack`（基于 `v2.3.1`，分支 `feat/enterprise-billing`）。
   - 前端代码仓：`gpustack-ui`（基于 `v2.3.1`，分支 `feat/enterprise-billing`）。
   - 后端计费模块位于 `gpustack/billing/`，通过 `gpustack.extension.Plugin` 静态扩展钩子接入（`pyproject.toml` 注册 `[project.entry-points."gpustack.plugins"] billing = "gpustack.billing.plugin:BillingPlugin"`）。
   - **独立 `BILLING_METADATA` 隔离**：`gpustack/billing/schemas.py` 必须声明独立的 `BILLING_METADATA = sa.MetaData()`，所有 `billing_*` 表模型显式设置 `metadata = BILLING_METADATA`（例如 SQLModel 基类使用 `class BillingSQLModel(SQLModel, metadata=BILLING_METADATA): pass`）。**严禁将 `billing_*` 模型放入核心 `SQLModel.metadata`，严禁在 `gpustack/schemas/__init__.py` 导入导出 `billing_*` 表，严禁修改 `gpustack/migrations/versions/` 或修改核心 `alembic_version`（线上保持 `c8d3e6f1a902`）**。
   - **路由直接挂载**：`BillingPlugin.setup(ctx)` 必须直接调用 `ctx.app.include_router(router, prefix="/v2/billing", dependencies=[Depends(get_current_user), Depends(management_scope), Depends(reject_system_principal)], tags=["Billing"])`（不能挂载到 `routes.py` 启动前已复制过的子 router 上）。
3. **前端路由、API 路径与权限/状态规范**：
   - `gpustack-ui` 的 `request` 实例（`@umijs/max`）已默认配置 `baseURL: '/v2'`（且 `/billing` 不在 `NoBaseURLAPIs` 排除名单中）。
   - 因此使用 `request(...)` 调用后端接口时路径**必须写 `'/billing/...'`**，禁止写 `'/v2/billing/...'`；若通过原生 `fetch` 或超链接下载文件，则显式使用 `'/v2/billing/...'` 且附带与 `request` 相同的租户头（`getTenantHeaders()`）。
   - **会话组织显式绑定请求头（`services.ts`）**：前端计费层必须将当前 `BillingSession` 绑定的 `currentOrganizationIdAtom` 注入请求头构造器，合并 `getTenantHeaders(method)`；当选定组织 `organizationId != null` 时，全部 33 个接口（含读写及 Blob 导出）均显式附带 `'X-Organization-Id': String(organizationId)`，防止脱离外部企业 overlay 构建时会话与服务端 `TenantContext` 分离。
   - **高精度表单、按行币种解析与服务端时区对齐**：
     - 前端表单对所有 `Numeric` 金额、单价、限额、分摊比例、汇率及税率字段必须读取 `*_str` 并以 `<InputNumber stringMode ... />` 回填与精确字符串提交，按行自身 `row.currency` 解析货币符号（`'USD' -> '$'`，`'CNY' -> '¥'`），禁止用行币种继承全局符号。
     - `GET /v2/billing/settings` 响应额外返回 `rollup_timezone`（字符串）与 `rollup_utc_offset_minutes`（整数，来自 `gpustack.utils.rollup_tz.rollup_offset_minutes()`），前端**必须按目标日期/时刻动态解析 `rollup_timezone` 对应 IANA 时区（支持夏令时 DST 双向切换，严禁以页面加载时静态偏移替代全年日历）**来对齐 Token 规则边界（`00:00:00`）、按 UTC 对齐算力/存储规则边界（`HH:00:00`），且编辑未改动边界时原样保留既有 ISO 字符串。
   - **项目选择器与会话级幂等键持久**：
     - 项目下拉选择器统一改为服务端分页搜索（`GET /billing/projects?search=...&page=...&perPage=50`），支持 `search` 匹配项目名/编码/成本中心/精确数字 `id`、支持 `require_org_owner` 服务端下推过滤与滚动翻页加载更多；编辑分摊规则时若选中项目不在前端本地缓存，应省略 `owner_principal_id`（不发 `null`）交由后端按已授权项目推导。
     - `BillingSession` 在租户会话上下文中持有 `invoiceIdempotencyKeys`（按参数指纹映射的 `Map<string, string>`），确保切换页签（含 `destroyOnHidden`）或多草稿并发时未确认幂等键不丢失。
   - Blob 下载在保存前**必须先校验 HTTP 响应状态与 `Content-Type`**（如 `application/json` 错误体需解析后报错，不可直接下载为 `.csv`）。
   - 前端请求与组件状态必须绑定当前 `currentOrganizationIdAtom` 与 `userAtom`（acting principal），切换组织/用户时必须通过 `AbortController.abort()` 取消在途请求并清空旧租户缓存数据，避免串租户。
   - `/usage/billing` 菜单与路由保持复用 `config/routes.ts` 中的 `./billing`（核对无 `routes.extensions.ts` 冲突），若因权限（如普通用户 vs 管理员）需要控制操作按钮，一律依据后端 `GET /billing/settings` 返回的 `capabilities` 对象判断。

---

## 二、数据库表设计与迁移规范（9 张业务表 + 1 张插件版本表）

> **精度约定**：所有金额、单价、数量及比例在数据库统一使用 `Numeric(20, 8)`（Python 类型 `Decimal`，禁用 `float` 累加）。SQLite 测试环境仅作单元测试兼容性模拟，真实生产精度以 PostgreSQL 17 / MySQL `NUMERIC(20,8)` 为准；单测验证数值时不得依赖 SQLite `REAL` 无损往返超大位数。
> **无跨核心表外键约束**：引用 `principals` / `model_routes` / `api_keys` 等核心表的 ID 列一律采用普通整型列（配合索引），不设跨核心表 `FOREIGN KEY`，保证历史审计和账单在主体删除后仍保留快照且可零冲突回滚到官方 `v2.3.1`。
> **并发安全迁移（`gpustack/billing/migrations.py`）**：
> - 从 `ctx.cfg.get_database_url()` 获取数据库连接字符串，若为空（如仅单测构造空 `Config()`）则安全跳过。
> - 使用同步引擎连接（`postgresql+asyncpg://` -> `postgresql://`，`mysql+asyncmy://` -> `mysql+pymysql://`，`sqlite+aiosqlite://` -> `sqlite://`），绝不复用 `async_engine.sync_engine` 跑 DDL。
> - 加数据库级别迁移互斥锁：PostgreSQL 使用 `pg_advisory_lock(hashtext('gpustack_billing_migrate'))`（`finally` 解锁）；MySQL 使用 `GET_LOCK('gpustack_billing_migrate', 30)`（`finally` `RELEASE_LOCK`）；SQLite 用进程内 `threading.Lock`。
> - 仅操作 `BILLING_METADATA` 中的 `billing_*` 表（含 `billing_schema_versions` 记录插件内部 schema 版本，及 9 张业务表，共 10 张计费表）；支持从 v1/v2/v3/v4 到 v5 增量幂等建表、补列（含 `billing_cost_allocations.model_route_id` 及索引与无歧义活跃 `ModelRoute` 回填、以及 `billing_request_org_grants` 持久授权回执表）、重建唯一索引，并以 `ON CONFLICT DO NOTHING` / 唯一键幂等插入 `billing_settings(id=1)` 默认配置行（默认币种 `CNY`、`currency_symbol='¥'`、`token_unit_size=1000000`）。
> - **v1 -> v5 迁移安全铁律**：
>   - 升级前必须预检启用中的非对齐定价规则（`enabled=True` 且 `effective_from`/`effective_to` 不符桶边界时**直接抛出 `RuntimeError` 报错中止**，列出违规规则 ID 与时间，严禁静默平移）；
>   - v1 历史无快照告警**严禁按当前 `billing_budgets` 目标回填**，升级补列时统一置 `scope_type='legacy_admin_only'`、`scope_id=NULL`、`budget_target_version=0`，仅平台管理员/组织 Owner 可见；
>   - 升级回填 `billing_cost_allocations`（`scope_type == 'model_route' AND model_route_id IS NULL`）时，必须采用**与 API 相同的租户可见性枚举活跃 `ModelRoute` 候选**（`_allocation_migration_visibility`，严禁对裸名提前按规则所属组织与平台 ID 预剪枝导致全局规则 `owner_principal_id IS NULL` 或跨组织可见规则漏迁非平台/跨组织共享路由）：仅对无歧义匹配到单一活跃 `ModelRoute.id` 的规则写入 `model_route_id`；若任意**启用中（`enabled=True`）**的分摊规则存在多条可见活跃路由匹配歧义或合并后比例之和超过 `100%`，**必须在提交与写入版本 `'4'`/`'5'` 前直接抛出 `RuntimeError` 列出冲突规则 ID 与候选路由 ID 中止迁移**；若启用规则匹配 `0` 条活跃路由则输出可处理告警日志，严禁静默留空或漏检歧义继续写入版本。

### 1. `billing_schema_versions`（插件独立版本记录）
- `version`: String(32) PK（当前 `'5'`，升级幂等补列/回填/迁移索引后写入 `'5'`）
- `applied_at`: UTCDateTime

### 2. `billing_settings`（全局计费配置，固定单行 id=1）
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 固定主键 `1` |
| `currency` | String(8) | 默认 `'CNY'`，支持 `'CNY'` / `'USD'` |
| `currency_symbol` | String(8) | `'¥'` 或 `'$'`（随 `currency` 服务端强制同步） |
| `usd_to_cny_rate` | Numeric(20, 8) | 汇率换算系数，默认 `7.20000000`（`> 0`） |
| `token_unit_size` | Integer | **固定只读常量 `1000000`**（每百万 Tokens，不允许通过 API 修改） |
| `default_input_price_per_1m` | Numeric(20, 8) | 兜底未配置定价模型时的输入单价（默认 `0`） |
| `default_cached_input_price_per_1m` | Numeric(20, 8) | 兜底缓存输入单价（默认 `0`） |
| `default_output_price_per_1m` | Numeric(20, 8) | 兜底输出单价（默认 `0`） |
| `default_gpu_hour_price` | Numeric(20, 8) | 兜底 GPU 实例卡时单价（默认 `0`） |
| `default_cpu_unit_hour_price` | Numeric(20, 8) | 兜底 CPU 实例单位时单价（默认 `0`） |
| `default_storage_gb_day_price` | Numeric(20, 8) | 兜底存储 GiB·天单价（默认 `0`） |
| `invoice_prefix` | String(32) | 账单编号前缀，默认 `'INV'` |
| `invoice_tax_rate` | Numeric(10, 6) | 默认税率（`0 <= r <= 1`），默认 `0` |
| `allow_unpriced_fallback` | Boolean | 当模型/资源无专属定价规则时是否采用兜底默认单价，默认 `True` |
| `gateway_sync_required_gen` | Integer | 硬预算网关配置待应用代际号，默认 `0`（硬预算创建/变更/删除同事务自增） |
| `gateway_sync_applied_gen` | Integer | 网关协调器实写确认后的已应用代际号，默认 `0` |
| `config_version` | Integer | 跨进程配置版本计数器，默认 `1`（凡定价/分摊/项目/预算/设置写提交均同事务自增，供多进程 `BudgetGuard` 15s 内感知失效） |
| `created_at` / `updated_at` | UTCDateTime | 时间戳 |

### 3. `billing_pricing_rules`（模型 / GPU 实例 / 存储定价规则）
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `name` | String(128) | 规则名称 |
| `resource_category` | String(32) | `'llm_token'` / `'gpu_instance'` / `'cpu_instance'` / `'persistent_volume'` |
| `match_key` | String(255) | 匹配键：Token 类填路由名或模型名（支持 `'*'`）；实例/存储类填 `sku` 或 `instance_type_name`（支持 `'*'`） |
| `model_route_id` | Integer (nullable) | 关联 `model_routes.id`（可选） |
| `operation` | String(64) (nullable) | 可选操作类型（`chat_completion` / `completion` / `embedding` / `rerank` / `image_generation` / `audio_speech` / `audio_transcription`），`NULL` 匹配全部 |
| `currency` | String(8) | `'CNY'` / `'USD'` |
| `input_price_per_1m` | Numeric(20, 8) | 未缓存输入 Token 单价（每百万 Tokens） |
| `cached_input_price_per_1m` | Numeric(20, 8) | 缓存命中输入 Token 单价（每百万 Tokens） |
| `output_price_per_1m` | Numeric(20, 8) | 输出 Token 单价（每百万 Tokens） |
| `per_request_price` | Numeric(20, 8) | 按次附加/单次请求单价（图像生成/TTS/STT 或单次费） |
| `unit_price` | Numeric(20, 8) | 按时/按量单价：GPU 为卡时、CPU 为单位时、存储为 GiB·天 |
| `priority` | Integer | 优先级，数字越大优先级越高，默认 `100` |
| `enabled` | Boolean | 是否启用，默认 `True` |
| `effective_from` | UTCDateTime (nullable) | 生效起时（**半开区间左闭 `[effective_from, effective_to)`**） |
| `effective_to` | UTCDateTime (nullable) | 生效止时（半开区间右开） |
| `description` | Text (nullable) | 备注 |
| `created_at` / `updated_at` | UTCDateTime | 时间戳 |

> **生效边界桶对齐校验（严禁日内/小时内任意时刻错配）**：
> - `resource_category == 'llm_token'`：`effective_from` / `effective_to` 必须对齐 `resolve_rollup_tz()` 本地自然日零点（`00:00:00`），否则接口返回 `422`；
> - `resource_category in ('gpu_instance', 'cpu_instance', 'persistent_volume')`：`effective_from` / `effective_to` 必须对齐 UTC 整点（`minute=0, second=0, microsecond=0`），否则接口返回 `422`。
>
> **确定性定价匹配顺序（单条唯一规则，严禁二义性）**：
> 在 `enabled=True`、`resource_category` 一致且事实基准时刻 `t` 满足 `(effective_from is None or effective_from <= t) and (effective_to is None or t < effective_to)` 的候选规则中，按 `(specificity_rank DESC, priority DESC, id DESC)` 取第 1 条：
> - `specificity_rank`: `4` = 精确 `model_route_id` + 精确 `operation`；`3` = 精确 `model_route_id` (`operation IS NULL`) 或 精确 `match_key` + 精确 `operation`；`2` = 精确 `match_key` (`operation IS NULL`)；`1` = `match_key == '*'` + 精确 `operation`；`0` = `match_key == '*'` (`operation IS NULL`)。
> - 无命中时：若 `allow_unpriced_fallback=True` 则回退 `billing_settings` 的默认单价（使用 `settings.currency`），否则返回全 0。
> - 若规则币种与结算/展示币种不同，按 `usd_to_cny_rate` 折算。

### 4. `billing_projects`（团队与项目成本中心）
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `code` | String(64) Unique | 项目编码（全局唯一，如 `proj-ai-core`） |
| `name` | String(128) | 项目名称 |
| `cost_center` | String(128) (nullable) | 财务成本中心代码 |
| `owner_principal_id` | Integer (nullable, index) | 所属组织 `principals.id`（`NULL` 表示平台级项目） |
| `lead_user_id` | Integer (nullable) | 负责人用户 ID |
| `lead_user_name` | String(128) (nullable) | 负责人名称快照 |
| `status` | String(32) | `'active'` / `'archived'`，默认 `'active'` |
| `description` | Text (nullable) | 描述 |
| `created_at` / `updated_at` | UTCDateTime | 时间戳 |

### 5. `billing_cost_allocations`（成本归属与百分比分摊规则 Chargeback）
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `name` | String(128) | 分摊规则名称 |
| `project_id` | Integer (index) | 归属目标项目 `billing_projects.id` |
| `owner_principal_id` | Integer (nullable, index) | 所属组织 `principals.id`（与目标项目的归属组织一致） |
| `scope_type` | String(32) | `'api_key'` / `'user'` / `'model_route'` / `'organization'` / `'resource_type'` |
| `scope_value` | String(255) | 匹配值（对应主体 ID 字符串、或路由名 / 资源类型） |
| `model_route_id` | Integer (nullable, index) | 关联 `model_routes.id`（`scope_type == 'model_route'` 创建/更新时强制解析绑定不可变路由 ID，非 `'model_route'` 作用域为 `NULL`） |
| `scope_label` | String(255) (nullable) | 展示标签快照 |
| `allocation_percent` | Numeric(7, 4) | 分摊比例 `0 < p <= 100` |
| `priority` | Integer | 同维度组优先级，默认 `100` |
| `enabled` | Boolean | 是否启用，默认 `True` |
| `created_at` / `updated_at` | UTCDateTime | 时间戳 |

> **唯一分摊口径（消除冲突与日内改名分裂）与并发串行校验**：
> - `POST/PUT /billing/allocations` 当 `scope_type == 'model_route'` 时必须解析并绑定活跃 `ModelRoute.id`（支持传入数字路由 ID、规范 `owner/name` 或租户可见范围内无歧义活跃裸名 `name`；编辑现有规则且未改动 `scope_value` 时保留原 `existing.model_route_id`；路由不存在或同名歧义时返回 `422`；非 `'model_route'` 作用域一律清空 `model_route_id=None`）。
> - 匹配固定按维度特异度顺序 `api_key (5) > user (4) > model_route (3) > organization (2) > resource_type (1)` 寻找命中的激活规则集合；其中 `scope_type == 'model_route'` **仅匹配 `llm_token` 事实**，绝不误匹配算力/存储 SKU：当事实携带 `fact.model_route_id` 时**严格按不可变 `rule.model_route_id == fact.model_route_id` 匹配**；当历史路由前事实 `fact.model_route_id IS NULL` 时，允许按无歧义 `rule.scope_value in route_allocation_keys` 匹配（含迁移期已回填 `model_route_id` 的历史规则），同时校验最终命中组最多覆盖 1 个非空 `model_route_id` 且总比例 `<= 100%`（异常歧义或超限时拒绝匹配避免错计）。在命中的最高维度内，若有本组织规则（`owner_principal_id == fact.organization`）则取本组织全部激活匹配规则，否则取平台级（`owner_principal_id IS NULL`）全部激活匹配规则；**严禁按 `priority` 对同维度兼容规则剪枝丢弃合法项目**（`priority` 仅作稳定排序），总分摊 + 未分摊 `unallocated` 严格守恒 `100%`。
> - 创建/更新分摊规则时：必须检验 `project_id` 存在且（若请求在组织作用域内）属于同一组织；若传入 `scope_type='user'` / `'api_key'` 且有组织上下文，校验其归属合规；使用进程内异步锁（及在 PostgreSQL/MySQL 上加同键行级/咨询锁）串行重查 `SUM(allocation_percent)`（当已绑定 `model_route_id` 时按 `(coalesce(owner_principal_id, 0), scope_type, model_route_id)` 分组，其余按 `(coalesce(owner_principal_id, 0), scope_type, scope_value)` 分组，区分平台级 `0` 与组织级），超 `100.0000` 一律抛 `422/400` 拒绝。

### 6. `billing_budgets`（预算与花费上限规则）
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `name` | String(128) | 预算名称 |
| `scope_type` | String(32) | `'platform'` / `'organization'` / `'user'` / `'project'` / `'api_key'` |
| `scope_id` | Integer (nullable) | 目标主体 ID（`scope_type='platform'` 时必须为 `NULL`） |
| `scope_label` | String(255) (nullable) | 目标名称快照 |
| `owner_principal_id` | Integer (nullable, index) | 所属组织 ID（非平台预算时必须填归属组织 ID） |
| `period_type` | String(32) | `'monthly'` / `'weekly'` / `'daily'` / `'total'` |
| `limit_amount` | Numeric(20, 8) | 预算上限金额（`> 0`） |
| `currency` | String(8) | `'CNY'` / `'USD'` |
| `alert_thresholds` | JSON | 阈值百分比整数列表（如 `[50, 80, 100]`，范围 `1..1000`） |
| `hard_limit_enabled` | Boolean | **超限硬拦截开关**，默认 `False`（注意：`scope_type='project'` 时，若入口无法可靠按分摊口径映射到单一项目，创建/更新启用 `hard_limit_enabled=True` 的 project 预算必须要么在 `enforce_resource_request` 精确按 api_key/user/model_route/org 匹配分摊规则判定，要么在前端明确标注且后端按最严格匹配执行，详见第五节） |
| `webhook_url` | String(512) (nullable) | 告警通知 Webhook URL（**仅展示给管理该预算的管理员，普通成员脱敏隐藏**） |
| `enabled` | Boolean | 是否启用，默认 `True` |
| `target_version` | Integer | 目标作用域版本号，默认 `1`（修改 `scope_type`/`scope_id`/`owner_principal_id`/`period_type` 任一项时自增） |
| `created_at` / `updated_at` | UTCDateTime | 时间戳 |

### 7. `billing_budget_alerts`（预算告警历史与去重记录）
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `budget_id` | Integer (index) | 关联 `billing_budgets.id` |
| `budget_target_version` | Integer | 触发时预算目标版本快照，默认 `1` |
| `scope_type` | String(32) | 触发时预算作用域快照（`'platform'`/`'organization'`/`'user'`/`'project'`/`'api_key'`） |
| `scope_id` | Integer (nullable, index) | 触发时目标主体 ID 快照 |
| `budget_name` | String(128) | 预算名称快照 |
| `owner_principal_id` | Integer (nullable, index) | 所属组织 ID |
| `period_key` | String(32) | 周期键（如 `'2026-12'` / `'2026-W50'` / `'2026-12-09'` / `'total'`；周键统一用 ISO 周年 `%G-W%V`） |
| `threshold_percent` | Integer | 触发阈值（如 `80`） |
| `current_spend` | Numeric(20, 8) | 触发时已消耗金额 |
| `limit_amount` | Numeric(20, 8) | 触发时预算上限 |
| `currency` | String(8) | 币种 |
| `status` | String(32) | `'triggered'` / `'acknowledged'` |
| `webhook_status` | String(32) | `'none'` / `'pending'` / `'sent'` / `'failed'` |
| `webhook_error` | Text (nullable) | 脱敏后的失败摘要（不含 URL 凭据与响应体敏感文本） |
| `acknowledged_by` | Integer (nullable) | 确认人 ID |
| `acknowledged_at` | UTCDateTime (nullable) | 确认时间 |
| `created_at` | UTCDateTime | 触发时间 |

> **数据库唯一约束去重与并发换人隔离**：`UniqueConstraint('budget_id', 'budget_target_version', 'period_key', 'threshold_percent', name='uix_billing_budget_alert_once')`。评估落库前须锁行（`FOR UPDATE`）校验 `billing_budgets` 的 `enabled`、`target_version`、`webhook_url`、`limit_amount`、`currency` 及 `alert_thresholds` 全部未变更（冲突时回滚释放锁并跳过写入）；先写入不可变快照字段及 `webhook_status='pending'`（若有 Webhook），释放 DB 事务后再流式发送 Webhook 并更新为 `'sent'` / `'failed'`。普通用户告警查询直接基于告警表自身不可变快照过滤，不依赖实时 join 预算当前目标。

### 8. `billing_invoices` & 9. `billing_invoice_items`（账单主表与账单明细快照表）
#### `billing_invoices`
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `invoice_no` | String(64) Unique | 账单编号（数据库唯一索引 + 冲突递增重试） |
| `idempotency_key` | String(128) Unique (nullable) | 幂等键（同请求指纹直接返回已创建账单；同键异参返回 `409 Conflict`；遗留 `idempotency_fingerprint IS NULL` 的 v1 账单逐项比对 `owner_principal_id`/`scope_type`/`scope_id`/`period_start`/`period_end`/`notes` 及明确传入的 `tax_rate`，不匹配或存在税率歧义返回 `409`） |
| `idempotency_fingerprint` | String(64) (nullable) | 请求指纹 SHA-256（覆盖 `owner_principal_id`/`scope_type`/`scope_id`/`period_start`/`period_end`/`tax_rate`/`notes`） |
| `period_start` | Date | 账期起（`<= period_end`） |
| `period_end` | Date | 账期止 |
| `scope_type` | String(32) | `'platform'` / `'organization'` / `'user'` / `'project'` |
| `scope_id` | Integer (nullable) | 目标主体 ID |
| `scope_name` | String(255) | 主体名称快照 |
| `owner_principal_id` | Integer (nullable, index) | 归属组织 ID（组织隔离基准） |
| `currency` | String(8) | 冻结结算币种 |
| `subtotal_amount` | Numeric(20, 8) | 明细 `amount` 精确累加和（在汇总层按 8 位保存） |
| `tax_rate` | Numeric(10, 6) | 冻结税率 |
| `tax_amount` | Numeric(20, 8) | `(subtotal_amount * tax_rate)` 量化到 `0.00000001`（或按分位舍入规则清晰量化） |
| `total_amount` | Numeric(20, 8) | `subtotal_amount + tax_amount` |
| `status` | String(32) | `'draft'` / `'issued'` / `'paid'` / `'void'` |
| `notes` | Text (nullable) | 备注 |
| `issued_at` / `paid_at` / `created_at` / `updated_at` | UTCDateTime | 时间戳 |

#### `billing_invoice_items`
| 列名 | 类型 | 说明 |
|---|---|---|
| `id` | Integer PK | 主键 |
| `invoice_id` | Integer (index) | 关联 `billing_invoices.id` |
| `resource_category` | String(32) | `'llm_token'` / `'gpu_instance'` / `'cpu_instance'` / `'persistent_volume'` |
| `item_name` | String(255) | 明细名称（如路由名或 SKU 名） |
| `dimension_info` | JSON (nullable) | 附注（`user_name`, `organization_name`, `project_name`, `operation`, `unit`, `pricing_rule_name`, `input_price_per_1m`, `cached_input_price_per_1m`, `output_price_per_1m`, `per_request_price`, `unit_price`, `uncached_input_tokens`, `allocation_percent`, `raw_input_tokens`, `raw_cached_tokens`, `raw_output_tokens`, `raw_request_count`, `raw_quantity`, `allocated_input_tokens`, `allocated_cached_tokens`, `allocated_output_tokens`, `allocated_request_count`, `per_request_source`, `reconciliation_warning` 等完整对账参数；分摊 `< 100%` 时主表展示列同步按比例折算并在 `dimension_info` 保留原始 `raw_*` 与精确小数归属量 `allocated_*`） |
| `input_tokens` | BigInteger | 总输入 Token（`prompt_token_count`，已含缓存；未缓存部分记在 `dimension_info.uncached_input_tokens`） |
| `cached_tokens` | BigInteger | 缓存命中 Token 数 |
| `output_tokens` | BigInteger | 输出 Token 数 |
| `request_count` | BigInteger | 请求次数（若按次计费则为已完成计费次数） |
| `quantity` | Numeric(20, 8) | 计费数量（小时 / GiB·天 / 总 Tokens / 1） |
| `unit` | String(32) | 计量单位（`'tokens'` / `'gpu_hours'` / `'unit_hours'` / `'gib_days'` / `'requests'`） |
| `unit_price` | Numeric(20, 8) | 结算单价快照 |
| `amount` | Numeric(20, 8) | 明细小计金额快照 |

### 10. `billing_request_org_grants`（网关跨组织请求级授权回执持久化表）
| 列名 | 类型 | 说明 |
|---|---|---|
| `request_id` | String(255) PK | 网关请求唯一标识（来自 `x-request-id`） |
| `user_id` | Integer (index) | 已通过校验的消费者用户 ID |
| `org_id` | Integer (index) | 已通过校验的消费组织 ID |
| `expires_at` | UTCDateTime (index) | 回执过期时刻（写入时设为 `utc_now() + max(3600, PROXY_TIMEOUT + 600)`） |

> 跨组织 Cookie/无密钥请求通过网关 `/token-auth` 或 marker 校验时，**强制要求请求头携带非空有效 `x-request-id`（长度 `1..255`）**；缺失或超长时立即以 `403` 拒绝准入（不再保留非持久无 ID 内存回退），通过后同步持久写入本表（独立子事务保存），避免因内存 LRU 容量淘汰（`_MAX_GRANTS`）、多副本分发或服务端重启导致在途长请求在退组后丢失组织归属；由 Leader `monitor()` 定时清理 `expires_at <= utc_now()` 的过期行。

---

## 三、多租户安全作用域与权限矩阵（P0 强制）

1. **禁止 `SYSTEM` 主体访问与禁止误用 `bypass_tenant_filter`**：
   - 新增依赖 `reject_system_principal(tenant: TenantContextDep)`：若 `tenant.user.kind == PrincipalType.SYSTEM`，立即抛出 `ForbiddenException(message="System principals cannot access billing APIs")`。
   - **平台管理员判定**：唯一认定 `tenant.is_platform_admin and tenant.user.kind == PrincipalType.USER`。禁止在任何计费代码里调用 `bypass_tenant_filter(tenant)`。
2. **统一服务端事实查询作用域（`build_billing_fact_scope`）**：
   所有汇总、趋势、环比、筛选下拉、明细、导出、分摊计算共用同一作用域解析函数：
   - **情形 A（平台管理员 + 无组织上下文 `tenant.current_principal_id is None`）**：
     - `scope == 'self'`：限定 `ModelUsage.user_id == tenant.user.id` / `MeteredUsage.creator_id == tenant.user.id`。
     - `scope == 'all'`：全平台可见，可按前端请求的 `organization_ids`（过滤 `consumer_principal_id`）等过滤。**绝不使用供应方 `owner_principal_id` 当消费租户**。
   - **情形 B（组织作用域管理员：`not tenant.current_is_personal_scope and tenant.current_principal_id is not None and (tenant.is_platform_admin or tenant.org_role == OrgRole.OWNER)`）**：
     - `scope == 'all'`：严格强制 `consumer_principal_id == tenant.current_principal_id`（`NULL` 行绝不纳入组织视图）。
     - `scope == 'self'`：严格强制 `consumer_principal_id == tenant.current_principal_id AND actor_id == tenant.user.id`。
   - **情形 C（组织普通成员：`not tenant.current_is_personal_scope and tenant.org_role == OrgRole.MEMBER`）**：
     - 忽略请求体传入的 `scope`，强制限定 `consumer_principal_id == tenant.current_principal_id AND actor_id == tenant.user.id`。
   - **情形 D（个人上下文：`tenant.current_is_personal_scope`）**：
     - 忽略请求体传入的 `scope`，强制限定 `actor_id == tenant.user.id AND (consumer_principal_id == tenant.user.id OR consumer_principal_id IS NULL)`。
   - 请求中任何筛选条件（`organization_ids` / `user_ids` / `api_key_ids` / `project_ids` / `model_names`）一律与上述授权谓词做 `AND` 求交并尽可能下推至 SQL `WHERE`。
3. **接口级读写权限总表**：
   - `GET /billing/settings`：任意登录用户（非 SYSTEM）可读；同步返回 `rollup_timezone` 与 `rollup_utc_offset_minutes`。
   - `GET /billing/pricing-rules`：任意登录用户（非 SYSTEM）可读；平台管理员全局态可见全部规则，其他调用方仅可见非 `llm_token` 规则、`match_key == '*'` 通配规则，以及其关联路由满足核心 `_model_route_grant_conditions(ctx)` 可见条件的 `llm_token` 规则（`model_route_id` 精确隔离，严禁暴露他租户私有或同名路由）。
   - `PUT /billing/settings`、`POST/PUT/DELETE /billing/pricing-rules*`：**仅限平台管理员**；`POST /pricing-rules/sync-models` 默认仅同步 `PUBLIC` / `AUTHED` 公开模型路由（`include_private=False`），若存在同名路由逐条以 `model_route_id` 精确绑定，不退化为歧义裸名规则。
   - `GET/POST/PUT/DELETE /billing/projects*`、`GET/POST/PUT/DELETE /billing/allocations*`：
     - `GET /billing/projects` 支持 `search`（SQL 下推匹配 `name` / `code` / `cost_center` / 精确数字 `id`）及 `require_org_owner: bool`（过滤 `owner_principal_id IS NOT NULL`）配合真实 SQL `COUNT(*)` / `OFFSET` / `LIMIT` 分页；
     - 平台管理员无上下文可管理所有；有组织上下文时绑定 `owner_principal_id == current_principal_id`；
     - 组织 Owner 仅可读写 `owner_principal_id == current_principal_id` 的项目与分摊规则；
     - 普通成员（非 Owner）：仅可只读查看自身相关作用域（或返回空/只读），不可写。
   - `GET/POST/PUT/DELETE /billing/budgets*`、`POST /billing/budgets/evaluate`：
     - 读写严格按 `owner_principal_id` / `scope_type` 隔离；
     - 非管理员/非 Owner 仅能读 `scope_type == 'user' and scope_id == user.id` 且符合当前上下文 `owner_principal_id` 的个人预算（`webhook_url` 脱敏隐藏），禁止写；
     - `POST /billing/budgets/evaluate` 仅评估调用方有权管理的预算（平台管理员在全局态评估全部；组织 Owner 仅评估本组织预算）。
   - `GET /billing/alerts`、`POST /billing/alerts/{id}/acknowledge`：
     - 仅限平台管理员或对应组织的 `OrgRole.OWNER`（普通用户只可看自己个人预算触发的告警且隐藏 `webhook_error` 中的敏感外联信息，不可越权确认组织告警）。
   - `GET /billing/invoices`、`GET /billing/invoices/{id}`、`POST /billing/invoices/generate`、`PATCH /billing/invoices/{id}/status`、`DELETE /billing/invoices/{id}`、`GET /billing/invoices/{id}/export`：
     - 平台管理员全局态可生成/管理全平台或跨组织用户/组织/项目账单；其中全局态生成的 `scope_type='user'` 跨组织账单（`owner_principal_id IS NULL`）**仅限全局平台管理员可见**，严禁混入个人上下文视图；
     - 组织 Owner 仅可为本组织生成（`scope_type='organization', scope_id=current_principal_id`，或属本组织成员的 `user` / 本组织的 `project`，且强制仅汇总 `consumer_principal_id == current_principal_id` 的事实，若传 `platform` 或 `scope_id is None` 或跨组织一律 `403`）、查看、流转与导出本组织账单；
     - 普通用户仅可只读查看与导出个人上下文账单（`scope_type == 'user' and scope_id == user.id and owner_principal_id == current_principal_id`，其中个人账单仅汇集 `actor == user.id AND (consumer == user.id OR consumer IS NULL)`），不能查看跨组织平台用户账单与组织汇总账单，不可生成/修改/删除账单；
     - `POST /billing/invoices/generate` 在 PostgreSQL / MySQL 使用 `REPEATABLE READ` 单快照事务（遇 SQLSTATE `40001` 序列化冲突最多重试 3 次），账期跨度上限 1830 天；**必须先查可见的幂等快照并校验指纹/遗留字段（不匹配返回 `409`），仅在无既有记录需要新建账单时才校验实时目标主体**；单张账单详情与导出必须通过单条 `LEFT OUTER JOIN` 在同一数据库快照中读取。

---

## 四、精准计费口径与导出约定（P0/P1 强制）

1. **Token 计费防双重计费与限幅**：
   - `model_usages.prompt_token_count` 已包含 `prompt_cached_token_count`。
   - 对每行计算：`cached = min(max(0, prompt_token_count), max(0, prompt_cached_token_count))`（若原值 `prompt_cached_token_count > prompt_token_count` 记录 `logger.warning`），`uncached = max(0, prompt_token_count - cached)`，`output = max(0, completion_token_count)`。
   - 按次计费门控：当命中规则 `per_request_price > 0` 且 `operation in ('image_generation', 'audio_speech', 'audio_transcription')` 时，必须通过**单条 `UNION ALL` + `ROW_NUMBER() OVER (PARTITION BY id ORDER BY src_prio ASC) = 1` 按主键确定性去重（归档 `src_prio=0` 优先于热表 `src_prio=1`）+ SQL `GROUP BY` 聚合查询**读取 `model_usage_details` 与 `model_usage_details_archive`（按主键去重并统计 `completed_details` 与 `total_details`），**严禁对明细表独立按最新展示名过滤**（须先按 `token_rows` 稳定关联标识匹配全量同组明细，最终展示名筛选仅施加在 rollup 层）；当多条 `ModelUsage` 共享同一关联键时，按 `id ASC` 在每行 `request_count` 上限内确定性分配，禁止首条吞掉整桶；仅当未回退历史且 `allocated_total_details < request_count` 或 `allocated_completed > request_count` 时标记 `reconciliation_warning='details_coverage_incomplete'`（不将正常未完成请求误报为缺失）。
2. **算力与存储换算 + 归档表同快照 SQL 聚合**：
   - 必须通过**单条 SQL `UNION ALL` + `ROW_NUMBER() OVER (PARTITION BY id ORDER BY src_prio ASC) = 1`（归档 `0` 优先于热表 `1`，对齐 `usage_archiver.py`，严禁使用整行 `UNION` 去重）+ 外层 `GROUP BY` 聚合**在同一数据库 MVCC 快照中读取 `metered_usage` 与 `metered_usage_archive` 并下推求和（杜绝同 `id` 跨表数值微差导致重复计费及 PostgreSQL `READ COMMITTED` 下 `UsageArchiver` 并发迁移丢行），使用 `Decimal` 计算：
     - `instance.uptime` (`gpu_instance`)：`gpu_hours = Decimal(quantity) * Decimal(sku_count) / Decimal(3600)`
     - `instance.uptime` (`cpu_instance`)：`unit_hours = Decimal(quantity) * Decimal(sku_count) / Decimal(3600)`
     - `storage.capacity` (`persistent_volume`)：`gib_days = Decimal(quantity) / Decimal(1024) / Decimal(86400)`（契约中 API 返回兼容字段名 `storage_gb_days` 与账单 `unit='gib_days'`）。
3. **统一时间、时区与 SQL 查询下推**：
   - `model_usages.date` 是按 `gpustack.utils.rollup_tz.resolve_rollup_tz()`（默认系统时区 / `GPUSTACK_TIMEZONE`）落库的日期；单次报表查询区间不得超过 5 年（1830 天）。
   - 全部 `filters`（`user_ids` / `organization_ids` / `api_key_ids` / `model_names` / `resource_categories`）必须在 SQL 层下推过滤（指定 `api_key_ids` 或不含算力存储时跳过 `metered_usage` 查询；不含 `llm_token` 时跳过 `model_usages` 查询）。
   - 按日期区间 `[start_date, end_date]`（两端均包含）查询 `metered_usage.bucket_start` 与 `model_usage_details.completed_at` 时，必须通过 `rollup_tz` 将 `[start_date 00:00:00, (end_date + 1d) 00:00:00)` 从 rollup 时区转换为 **naive UTC** 时间窗 `[utc_start, utc_end)`，确保 Token 费用、GPU/存储费用与「用量统计」页面 100% 日历对齐！
   - 预算周期键（`period_key`）与时间起止同样基于 `resolve_rollup_tz()` 当前日期生成：月 `%Y-%m`、周 ISO `%G-W%V`、日 `%Y-%m-%d`、总计 `total`。
4. **金钱 Wire Format（兼容精度与前端展示）**：
   - 所有金额/单价在后端用 `Decimal` 完成汇总、加减、比例分摊与税额计算（严禁前端 JS 把每行 `total_cost` 相加充当总计！）。
   - JSON 响应中所有金额字段同时保持稳定数值（`float(amount.quantize(Decimal('0.000001')))` 供 ECharts 绘图及数值比较）与可选高精度字符串字段 `*_str`（如 `total_cost_str: "123.45678900"`，保留 8 位小数；在单价规则和账单接口务必同时提供精确数值与 `*_str`），确保大金额及 8 位小数不丢精度。
5. **导出安全性与限制**：
   - 导出接口（`/billing/breakdown/export`、`/billing/chargeback/export`）忽略前端分页参数，采用固定二级排序（如 `ORDER BY total_cost DESC, key ASC`），单次导出上限 `100,000` 行（超出返回 `422` 提示缩小日期范围，绝不静默截断返回成功）。
   - CSV 统一带 UTF-8 BOM (`\xef\xbb\xbf`)，所有单元格文本（含表头、备注、实体名称）过滤前导空白/控制字符（如 `\x00-\x1f`）后若首字符属于 `= + - @ \t \r` 则加单引号 `'` 前缀防公式注入。
   - HTML 导出使用 `html.escape(..., quote=True)` 对全部字段转义，并设置响应头 `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; img-src data:;`。

---

## 五、网关与直连消费路径硬预算拦截全闭环（P0 强制）

1. **`BudgetGuard` 内存缓存 + `on_authenticated` + 直连入口拦截**：
   - `BudgetGuard` 维护轻量级不可变预算快照（15s TTL，增删改预算/定价/设置后本进程立即失效并同事务递增 `billing_settings.config_version`，其他进程在 15s TTL 刷新时比对 `config_version` 与历史水位校验摘要，任一变化自动全量失效，无 `Session`/无 `Request`/无异常对象缓存；每次拦截必须新建 `ForbiddenException(message=..., is_openai_exception=True)` 防 issue #5121 内存泄漏）；刷新使用按预算 ID 粒度的独立异步锁与最多 5 次代际冲突重试，**重试耗尽时 Fail-Closed 抛出 `503 ServiceUnavailableException`**，绝不返回陈旧/空比率放行；
   - **`total` 预算严格 48 小时历史封存与冷热去重全维度（含逐行 `ModelUsage.id` 顺序）SHA-256 水位校核**：`sealed_end = (utc_now() - timedelta(hours=48)).astimezone(rollup_tz).date() - timedelta(days=1)`，确保每个被封存的自然日已结束至少满 48 小时（`hot_start = sealed_end + timedelta(days=1)`，即至少保留前天、昨天和今天为热窗口直至前天结束满 48h）；历史基线绑定 `(budget_id, sealed_end, config_version, budget.currency)`。`historical_usage_watermark` 对 `date <= sealed_end` / `< boundary` 的历史区间：
     - **`ModelUsage` 逐行摘要**：按 `ModelUsage.id ASC` 逐行读取全部计费相关列（`id`, `date`, `model_id`, `model_name`, `model_route_id`, `consumer_principal_id`, `user_id`, `api_key_id`, `access_key`, `provider_id`, `provider_name`, `provider_type`, `operation`, `model_route_name`, `prompt_token_count`, `prompt_cached_token_count`, `completion_token_count`, `request_count`），确保捕获按次配对顺序（`id ASC`）及逐行缓存限幅变化（杜绝共享同一 12 元组的多汇总行互换路由名称或请求数导致有效计费金额改变却摘要不变）；
     - **冷热 `PER_REQUEST` 明细与 `MeteredUsage`**：**先通过 `_prefer_archived_rows` 单条 SQL 在同快照下完成冷热表主键去重与归档优先**（`MeteredUsageArchive` + `MeteredUsage`、`ModelUsageDetailsArchive` + `ModelUsageDetails`），再按全部计费维度与用量/完成次数 `GROUP BY` 聚合（含 `MIN(date)`），并做标准化排序与 **SHA-256 摘要**；
     - `BudgetGuard._ensure_budget_window` 每 15s TTL 对比该摘要与 `config_version`，即使发生等量跨组织重归属、模型/路由改派、冷热表重叠主键数值变动或同键多 `ModelUsage` 行重排交换，也能立即触发 `_historical_spend` 失效重算。
   - 算力/存储资源硬预算与 `metered_fact` 计量主体保持严格一致：区分显式 `actor_user_id=None`（绝不误回退当前操作者），且资源项目分摊固定 `api_key=None`（管理 API Key 自身仅受 `scope_type='api_key'` 硬预算约束，不抢占资源项目分摊）；`model_route` 分摊在准入（`BudgetGuard._matching_project_ids` 解析 `allocation_route_target` 获取 `model_route_id` 与路由键）与计费引擎（`engine.shares`）共用不可变 `model_route_id`（有 `model_route_id` 时严格按 ID 匹配、仅无 `model_route_id` 历史行才无歧义回退 `route_allocation_keys`），直连推理同时在 `ModelUsageMetrics` 保留准入时捕获的 `model_route_name`，消除日内 `ModelRoute` 改名造成准入与计费项目分裂。
   - **请求级已验证消费组织持久绑定与防逐出（`#13`）**：
     - 授权层与计量层共用严格 ASCII 正整数解析 `parse_strict_org_id`（拒绝 `+5`、空格等）；非 API Key 请求显式携带无效、非严格十进制或无权 `X-Organization-Id` 时，`/token-auth` 与准入层**一律直接拒绝 `403`**（绝不静默回落个人作用域）；
     - 直连推理链路通过 `ModelUsageMetrics` 不可反序列化的 Pydantic `PrivateAttr`（`_verified_consumer_org_id`，并纳入 `_make_buffer_key` 隔离防止与未验证指标合并）直接随请求对象携带准入期已验证消费组织，流式推理耗时任意长或在途期间被移出组织均不回落个人作用域，外部 JSON 反序列化无法伪造；
     - 网关链路在 `ext_auth.py` `allowed_headers` 转发 `{"exact": "x-request-id"}`；`/token-auth` 与 `enforce_for_gateway_marker` 对跨组织 Cookie/无密钥请求（`api_key is None and org_id != user.id`）**强制要求有效非空 `x-request-id`（`1..255` 字符，缺失或空白超长直接拒绝 `403`，移除非持久无 ID 内存回退）**，在内存缓存优先淘汰已过期条目的同时，将跨组织请求回执持久写入 `billing_request_org_grants`（主键 `request_id`，绑定 `(user_id, org_id, expires_at)`，TTL 为 `max(3600, int(envs.PROXY_TIMEOUT) + 600)`），彻底杜绝在途请求因内存 LRU 满载逐出、多副本调度或服务重启而丢失组织归属；`accumulate_gateway_metrics` 入队与 `store_usage_metrics` 刷盘均核验内存及 `billing_request_org_grants` 并保留归属，仅对已删除主体/组织做 FK 安全校验，而新请求准入与 `/token-auth` marker 校验仍强制核查实时组织成员资格，成员撤销后立即返回 `403`。
   - 仅在消费路径生效，绝不拦截 `/v2/billing/*`、`/auth/*`、`/v2/users/*`、`GET /v1/models`、`GET /v1-openai/models`、`/v2/benchmark-proxy/*`、`/healthz` 以及 GPU 实例 `stop` / `delete` 等减支操作。
   - **Higress 网关常驻服务端鉴权 Fail-Closed 门禁与 Envoy 数据面实时确认（`gpustack/gateway/ext_auth.py`、`gpustack/gateway/utils.py`、`gpustack/server/gateway_auth_reconciler.py`、`gpustack/billing/plugin.py`）**：
     - 启动期 `ext_auth_init_spec_diff` 必须同时设置 `failStrategy="FAIL_CLOSE"`、`failure_mode_allow_authenticated=False`，保留已有 CR 中的 `billing_sync_generation`（防旧 Leader 防倒退校验被削弱），并剥离 `unrestricted` 与 `PUBLIC` 规则，消除网关启动窗口及模块故障放行；
     - **常驻门禁（Zero-xDS Toggle Gap）**：当 `BillingPlugin` 启用并在 `BillingPlugin.setup` 开启协调器常驻门禁（`_billing_permanent_gate=True`）时，`GatewayAuthReconciler` 自部署/启动初始即始终发布 `fail_closed=True`（`failStrategy="FAIL_CLOSE"`、`failure_mode_allow_authenticated=False`、`public_routes=[]` 且全部密钥不下发 `unrestricted`），使后续硬预算开关切换不再依赖增量 xDS 下发消除旧 `PUBLIC`/`unrestricted` 放行窗口（同时保留非计费单测直接调用辅助函数的默认向后兼容行为）；
     - `authorization_request.allowed_headers` 必须包含 `{"exact": "x-organization-id"}` 与 `{"exact": "x-request-id"}`，确保 Cookie / 无 Key 代理请求的组织上下文与请求标识完整透传至 `/token-auth`；
     - 在 `build_local_auth_tables` 与路由规则同步时，若处于常驻门禁、存在激活硬预算或 `gateway_sync_applied_gen < gateway_sync_required_gen`，强制写 `failStrategy="FAIL_CLOSE"`、`failure_mode_allow_authenticated=False`、剥离 `PUBLIC` 规则并移除受约束密钥 `unrestricted`（常驻门禁/`platform`/`project` 级移除全部密钥 `unrestricted`）；
     - 启用或收紧硬预算采用**两阶段激活 + Envoy 数据面 `/config_dump` 全链激活确认**：写入 K8s `WasmPlugin` CR 后、推进 `gateway_sync_applied_gen` 前，协调器必须轮询全部服务中的 Envoy 管理端点（`GPUSTACK_BILLING_ENVOY_ADMIN_URLS`，`GatewayModeEnum.embedded` 默认 `http://127.0.0.1:15000`，`external`/`incluster` 模式未配置则 Fail-Closed 拒绝确认），逐副本校验：
       1. 存在活跃 HTTP Connection Manager 链（遍历所有 `dynamic_listeners[*].active_state.listener` 的 `filter_chains` 及 `default_filter_chain`），且**每条活跃 HTTP 链**均挂载 `f"{gateway_namespace}.{ext_auth_resource_name}"` 过滤器并满足 `HttpFilter.disabled is not True`（拒绝零链或局部漏挂）；
       2. 对每个挂载过滤器的 Wasm 配置（ECDS 或内联），确认 `fail_open is not True`、`billing_sync_generation >= required_gen`、`failure_mode_allow_authenticated is False`，`_rules_` 与整份配置中任何 `typed_per_filter_config[filter_name]` / `per_filter_config[filter_name]`（含嵌套包装字段）均不含 `disabled: True` 或 `access_policy == "public"`，且受限条件下 `local_auth.keys/refs` 无 `unrestricted`；
       3. 任一副本不满足或超时未收敛绝不推进 `applied_gen`，接口返回 `503` 且**目标硬预算保持未启用**。
   - **`/token-auth` Marker 与匿名 PUBLIC 修复（`gpustack/routes/token.py`）**：
     - 签发 `AUTH_CACHE_HEADER` marker 时，一并签名消费组织归属 `org_id` 与原始 `"org_header"` 请求头；在 `AUTH_CACHE_HEADER` 缓存命中路径先验证 `org_header` 与当前 `X-Organization-Id` 一致（同连接切换组织头时判为未命中并强制重鉴权），随后调用 `gateway_token_auth(request)` 验证请求确由可信网关发出，再调用 `BudgetGuard.enforce_for_gateway_marker(...)` 核验 `PrincipalType.USER`（拒绝 `SYSTEM`）、`user.deleted_at`、`user.is_active`、`api_key.deleted_at`、`api_key.expires_at`，若 `api_key is None` 且 `org_id != user.id` 须调用 `resolve_tenant_context` 复核用户仍属该组织有效成员，再结合该已验 `org_id` 检查硬预算，超限直接 `403` 拒绝；
     - 在常规 `/token-auth` 路径：若 `user is None and policy == AccessPolicyEnum.PUBLIC`，也必须检查 `platform` 级硬预算；若调用方受任一 `hard_limit_enabled` 预算约束，将签发的 `AUTH_CACHE_HEADER` 过期时间从 5 分钟缩短至 `30` 秒（已消耗 `>= 95%` 时缩短至 `5` 秒）。
   - **直连 API 路由精确拦截**：
     - 在 `gpustack/routes/openai.py`（`parse_request_body` 解析出 `model_name` 后）、`gpustack/routes/gpu_instances.py`（创建、`PUT /v2/gpu-instances/{id}/start` 启动停机实例、及 `_resolve_volume` 编辑停机实例自动新建持久化存储卷）、`gpustack/routes/gpu_instance_persistent_volumes.py`（确定 `create_obj.owner_principal_id` 后）均调用 `await BudgetGuard.enforce_resource_request(...)`，补齐按 `model_name`、目标 `owner_principal_id`（组织）和匹配项目 `project` 的硬预算拦截！

---

## 六、Webhook SSRF 实时发送防护（P0 强制）

- 校验函数 `validate_and_resolve_webhook_url(url: str) -> tuple[str, list[str]]`：
  - **保存校验 + 发送前实时校验**（防 DNS Rebinding）。
  - **仅允许 `https://`**（除非环境变量 `GPUSTACK_BILLING_ALLOW_PRIVATE_WEBHOOKS=true` 时才允许 `http://` 与私网/回环测试地址用于内部测试）。
  - 禁止 URL 中携带 `username`/`password`；对输入域名解析全部 `A`/`AAAA` 地址（包括 IPv4-mapped IPv6），任一解析 IP 属于 `is_loopback`、`is_private`、`is_link_local`（含 `169.254.0.0/16`）、`is_reserved`、`is_multicast`、`is_unspecified` 且未开启白名单环境变量时一律拒绝。
  - 发送时构造独立 `httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=5.0)`，必须使用 `client.stream("POST", ...)` 仅校验 HTTP 状态码即关闭连接，严禁缓冲完整响应体（防大响应体 OOM）；记录 `webhook_status` 时对错误信息脱敏，绝不将 query token 或响应体写入日志与数据库。

---

## 七、全部 33 个 REST 接口路径与方法清单（与前端 `/billing/...` 严格对应）

- `GET /v2/billing/settings`、`PUT /v2/billing/settings`
- `GET /v2/billing/pricing-rules`、`POST /v2/billing/pricing-rules`、`PUT /v2/billing/pricing-rules/{id}`、`DELETE /v2/billing/pricing-rules/{id}`、`POST /v2/billing/pricing-rules/sync-models`
- `POST /v2/billing/summary`、`POST /v2/billing/breakdown`、`POST /v2/billing/breakdown/export`
- `GET /v2/billing/projects`、`POST /v2/billing/projects`、`PUT /v2/billing/projects/{id}`、`DELETE /v2/billing/projects/{id}`
- `GET /v2/billing/allocations`、`POST /v2/billing/allocations`、`PUT /v2/billing/allocations/{id}`、`DELETE /v2/billing/allocations/{id}`
- `POST /v2/billing/chargeback`、`POST /v2/billing/chargeback/export`
- `GET /v2/billing/budgets`、`POST /v2/billing/budgets`、`PUT /v2/billing/budgets/{id}`、`DELETE /v2/billing/budgets/{id}`、`POST /v2/billing/budgets/evaluate`
- `GET /v2/billing/alerts`、`POST /v2/billing/alerts/{id}/acknowledge`
- `GET /v2/billing/invoices`、`POST /v2/billing/invoices/generate`、`GET /v2/billing/invoices/{id}`、`PATCH /v2/billing/invoices/{id}/status`、`DELETE /v2/billing/invoices/{id}`、`GET /v2/billing/invoices/{id}/export`
