# 企业本体工作台 WSL 验收平台实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal** · 在 WSL 部署完整的本体工作台与本地依赖，为手工验收和可重复执行的自动化提供独立数据边界。

**Architecture** · 一个 `yunhezhiyuan-ontology` Compose 项目运行应用和 TrustGraph 依赖。手工与自动化各用固定 PostgreSQL 数据库、应用角色和企业 Workspace。用例目录决定目标、模型和数据准备，固定环境的写入用例恢复基线，空环境用例才分配临时存储。

**Tech Stack** · WSL Ubuntu、Docker Compose、Nginx、FastAPI、PostgreSQL 16、TrustGraph 2.11.7、Workbench 2.4.0、RabbitMQ、Cassandra、Qdrant、Garage、Docling、Python 3.12、React/Umi、Chrome CDP。

**Spec** · [WSL 验收环境与 test-ontology 设计](../specs/2026-11-23-wsl-ontology-test-platform-design.md)

## 全局约束

- 应用和依赖始终使用 Compose 项目名 `yunhezhiyuan-ontology`。新环境使用本机卷，旧手工数据无需迁移。保留原有未提交改动、旧卷和 UAT 数据。无关 Docker 停机仅针对明确清点的容器。
- 手工使用 `https://ontology.lvh.me/`，固定自动化使用 `https://ontology-auto.lvh.me/`，空环境用例使用 `https://ontology-empty.lvh.me/`，原版 Workbench 使用 `https://trustgraph.lvh.me/`。业务联调和浏览器测试全部走 WSL 的 HTTPS 443 域名，验证证书与主机名。依赖探针在 Compose 私有网络运行。
- 固定自动化数据库 `ontology_auto` 和固定企业 Workspace 跨轮复用。只有目录标记 `scope = "empty"` 的空环境类用例可以创建临时数据库和 Workspace。手工数据库为 `ontology_manual`。每个企业独立 Workspace。账户、应用角色和服务令牌按环境和企业分开配置。
- 默认全量用固定模型响应。显式 `--mode live` 才调用已配置的测试模型，限定为合成资料的抽取与证据问答。固定和真实生成 Flow 独立，向量模型与维度一致。固定模式缺少匹配响应时失败，真实模式缺配置时阻塞。
- 统一入口在本机 WSL 运行，测试执行在 Docker。私有 `test-config.toml` 权限为 `0600`，报告、公开环境示例、镜像及归档中没有运行凭据。测试退出码为通过 `0`、断言失败 `1`、环境阻塞 `2`。
- 后端单测命令从 `backend/` 运行 `uv run --locked python -m unittest -v [模块]`。Compose 和 `./ontology-tests` 命令从 `deploy/ontology-wsl/` 运行。测试运行器单测从仓库根通过 `uv run --project backend --locked` 运行。业务验收和发布不以进程存活或 OpenAPI 可读作为唯一依据。
- 每项任务独立验证。提交前用 `git diff --cached --name-only` 核对范围。已有未跟踪文件或混合改动无法单独提交时，用实施记录保存该任务的检查点，保留原有未提交状态并继续测试。

## 文件与实施顺序

| 顺序 | 文件边界 |
| --- | --- |
| 1 | `backend/test_env_config.py`、`backend/test_env_init.py`、`schema.sql`、测试配置示例。定义配置、会话更新和环境身份。 |
| 2 | `deploy/ontology-wsl/compose.yaml`、`trustgraph.compose.yaml`、`trustgraph/bootstrap.json`、`backend/test_env_trustgraph.py`。启动共享依赖、创建 scoped Flow、验证本地读写。 |
| 3 | `deploy/ontology-wsl/nginx.conf`、`compose.host.yaml`、两个 Dockerfile 与应用就绪接口。固定四个 HTTPS 入口。 |
| 4 | `tests/ontology/fixtures/`、`fixture_model.py`、`fixtures.py`、`deploy/ontology-wsl/ontology-wsl`。准备样例、模型和统一启动入口。 |
| 5 | `tests/ontology/cases.toml`、`runner.py`、`runtime.py`、`deploy/ontology-wsl/test-runner.Dockerfile`、`ontology-tests`。实现选例、环境复用、恢复和报告。 |
| 6–8 | `tests/ontology/test_bootstrap_access.py`、`test_templates_tbox.py`、`test_documents_search.py`、`test_graph_agent.py`、`test_browser.py`。填充可执行用例。 |
| 9 | `.agents/skills/test-ontology/SKILL.md` 与 WSL 使用说明。验收、归档和本机切换。 |

## 重点复核

1. 配置后部重复用户名或把旧用户名绑到另一企业时，初始化失败且之前的变更也不落库。见任务 1。
2. 自动和空环境都停着时，Nginx 仍可冷启动，手工 HTTPS 登录正常，关闭的域名返回 503。见任务 3。
3. 隔离测试用错域名、库或 Workspace 时，运行器在第一次业务写入前终止。见任务 5。
4. 模板提取改变全局候选，图索引回滚改变活动指针。用例失败也要恢复，恢复失败时下一轮阻塞。见任务 6、8。
5. 固定模式有未识别的模型请求、上轮还有在途任务或无真实模型配置时，固定与真实 Flow 不会串用。见任务 4、7。

---

### 任务 1 · 配置、数据库迁移和账号初始化

**文件** · 新建 `backend/test_env_config.py`、`backend/test_env_init.py`、`backend/test_env_state.sql`、`backend/test_test_env_init.py` 和 `deploy/ontology-wsl/test-config.example.toml`。修改 `backend/schema.sql`。对照现有 `auth.password_hash`、`create_user.create_user` 和 FastAPI lifespan。

**接口** · `load_config(path: Path) -> TestConfig`。`sync_identities(conn, settings: LaneConfig) -> SyncResult` 使用调用方事务，接收已通过结构验证的配置。`LaneConfig` 包含 `lane`、`origin`、`database`、管理员与公司/Workspace 清单。`SyncResult` 只含新增、更新、撤销会话数和安全摘要。

- [ ] 写 `test_config_rejects_cross_lane_workspace_and_duplicate_login`，断言小写化后的重复用户名、相同 Workspace、公司 ID 冲突和非本地验收入口均失败。写 `test_sync_conflict_rolls_back_and_password_rotation_revokes_only_target`，断言冲突后计数不变，密码不变时散列与会话不变，真改密只撤销目标账号会话。
- [ ] 运行 `uv run --locked python -m unittest -v test_test_env_init`，确认新接口用例失败。
- [ ] 实现 TOML 解析、全配置预检查、配置归属记录和按环境锁定的事务执行。角色或租户身份冲突直接失败，已管理账号可改显示名和密码。移除 `schema.sql` 末尾固定 buyer/supplier 种子，并将样例准备放在任务 4。
- [ ] 重跑单测及现有 `test_auth`、`test_templates`。配置示例使用占位引用，检查移除配置项不会自动删用户或公司。数据库真实事务在任务 6 再验一次。
- [ ] 独立提交配置、初始化和迁移，提交信息 `feat: add scoped ontology test identity bootstrap`。

### 任务 2 · 本地 PostgreSQL、TrustGraph 与 Docling

**文件** · 修改 `deploy/ontology-wsl/compose.yaml`。新建 `deploy/ontology-wsl/trustgraph.compose.yaml`、`deploy/ontology-wsl/trustgraph/bootstrap.json`、`backend/test_env_trustgraph.py`、`backend/test_test_env_trustgraph.py`。

**接口** · `ensure_workspace(settings: LaneConfig, company: CompanyConfig) -> WorkspaceBinding`。`WorkspaceBinding` 返回企业 ID、Workspace ID 和 scoped 凭据引用。`probe_workspace(binding: WorkspaceBinding) -> ProbeResult` 核对正式 Flow/集合、Librarian、三元组通道和文档/图向量服务。公司运行配置继续生成 `TrustGraph(company)` 所需的 per-company 参数。

- [ ] 写 `test_workspace_reuse_and_foreign_binding_rejection` 及 `test_probe_requires_scoped_storage_and_queue`。断言同配置复用同一 Workspace，缺专用 Flow 或令牌越界时就绪失败。
- [ ] 运行 `uv run --locked python -m unittest -v test_test_env_trustgraph`，确认新接口尚未通过。
- [ ] 从同版本上游部署模板及已验证本地仓库接口裁定服务闭包。Compose 启动本地 `postgres`、`rabbitmq`、`cassandra`、`qdrant`、`garage`、`tg-gateway`、控制与处理服务、`docling-jobs`、`tg-workbench`。明确数据卷、可执行的健康检查、镜像版本、私有 DNS、Docling 并发和离线模型资源。专用 worker 使用仓库 `docling_job_worker.py`。将已有 `docling-parse-flow.json`、`document-index-flow.json` 纳入启动输入。候选使用独立于旧入口的服务键 `ingress`、`manual-api`、`manual-worker`，避免预验时重建旧前后端。
- [ ] 实现幂等创建或校验。撤销测试数据库默认授予 `PUBLIC` 的 `CONNECT`，只给对应应用角色授权。企业 Workspace 各自分配。正式发布使用已有 scoped `pilot` Flow 与正式集合契约，准备 `ontology-docling-parse`、`ontology-docling-staging`、`ontology-document-index`、`ontology-document-search`。校验当前 WebSocket bearer 支持，保留已有网关改动。初始化或探针报错时指明具体依赖。
- [ ] 重跑单测。使用测试运行目录的 `compose.env` 验证 Compose，启动批准的本地候选服务后，检查 PG 查询、Librarian 接收合成 PDF、Docling 返回页和表格，以及独立探针集合的三元组写入读回。任务 4 启动模型后再验证向量实际读回。记录初始资源峰值和缺失依赖。

  ```sh
  docker compose --env-file "$HOME/yunhezhiyuan-ontology/test/compose.env" -p yunhezhiyuan-ontology -f compose.yaml -f trustgraph.compose.yaml config --quiet
  ```
- [ ] 独立提交 Compose 与 scoped bootstrap，提交信息 `feat: run local TrustGraph and Docling dependencies`。

### 任务 3 · 同一 443 上的四个 lvh.me 入口

**文件** · 修改 `deploy/ontology-wsl/nginx.conf`、`deploy/ontology-wsl/backend.Dockerfile`、`deploy/ontology-wsl/frontend.Dockerfile`、`backend/main.py`。新建 `deploy/ontology-wsl/compose.host.yaml`、`tests/ontology/test_https.py`。

**接口** · `GET /api/test-ready` 在测试部署中返回 `{lane, ready, database_id, workspace_ids}` 的安全目标摘要。`lane` 为 `manual`、`auto`、`empty`。证书与代理外的依赖就绪由任务 2 提供。测试入口均为本计划开头列出的 HTTPS 域名。

- [ ] 写 `test_manual_https_survives_inactive_profiles`、`test_cookie_and_origin_are_host_scoped`。断言手工可登录，未启动的自动/空环境返回 503，未知 Host 返回 421，Cookie 为 `Secure`、`HttpOnly` 且没有宽域属性。把一域登录态拿到另一域得到 401，跨 Origin 写入得到 403。
- [ ] 用现有代理验证自动化域名缺路由的预期失败。测试只读路径和目标状态，业务登录留待候选样例就绪。
- [ ] 实现一个 Nginx 入口和独立 vhost。内部 Compose 网络为 Nginx 配置四个域名别名，按请求解析可选后端，避免 Nginx 启动依赖自动/空环境必定在线。`compose.host.yaml` 只在实际切换时发布 `127.0.0.1:443:443`。使用已有 `*.lvh.me` 证书，只有 Nginx 挂载私钥。测试容器仅信任公开 CA，Chrome 保持证书校验。
- [ ] 按 lane 设置 FastAPI `ONTOLOGY_ALLOWED_HOSTS`，限制可信代理，转发 `Host` 与 `X-Forwarded-Proto`，保留现有同源写入检查。原版 Workbench 路由转发所需 HTTP 与 WebSocket。就绪状态由初始化成功和目标标识校验共同决定。
- [ ] 在私有网络运行 `nginx -t` 并核对 TLS SNI、未知 Host、空环境未启动的 503、Workbench WebSocket。任务 4 的候选样例就绪后，`curl --fail --cacert /run/ontology-ca/ca.pem https://ontology-auto.lvh.me/api/test-ready` 应返回 `lane=auto`，随后重跑两个路由回归并验证实际会话。
- [ ] 独立提交 HTTPS 路由与就绪契约，提交信息 `feat: add isolated lvh.me test routes`。

### 任务 4 · 固定/真实模型、样例和统一启动

**文件** · 新建 `tests/ontology/fixture_model.py`、`tests/ontology/fixtures.py`、`tests/ontology/test_fixture_model.py`、`tests/ontology/fixtures/manifest.toml` 及其合成 PDF/TTL/OWL。新建 `deploy/ontology-wsl/ontology-wsl`，修改两个 Compose 文件及构建白名单。

**接口** · `ontology-wsl up manual|auto [--mode fixed|live]` 对固定目标幂等启动。`ontology-wsl up empty --run-id ID` 只供空环境测试。`ensure_fixtures(client, fixture_ids: tuple[str, ...]) -> FixtureState` 校验并补齐用例前置条件。`FixtureState` 记录业务 ID、证据文件与物理页。

- [ ] 写 `test_fixed_model_unknown_prompt_fails_without_fallback`、`test_fixture_seed_rerun_preserves_manual_edits` 和 `test_live_requires_scoped_config_and_idle_queue`。断言未知固定请求失败，重复启动保留手工修改，尚有 queued/running 作业或真实凭据缺失时禁止选 live。
- [ ] 运行 `uv run --project backend --locked python -m unittest discover -s tests/ontology -p test_fixture_model.py -v`，确认新接口的预期失败。
- [ ] 实现通过现有 TrustGraph provider 接口调用的固定端点。固定响应根据版本化合成样例和请求对应的证据 ID 生成，提供固定维度嵌入。用 dedicated provider URL 证明固定模式的请求只到本机端点。为自动化配置专用 live 生成 Flow，使用单独密钥、相同嵌入，不更新全局模型配置。退出真实模式时恢复自动化 fixed 路由并核验。
- [ ] 实现统一启动顺序：共享依赖健康 → 身份与 Workspace 初始化 → API/worker → 样例与实际读回 → 就绪。准备每类两家共性样例企业、固定开户目标及两跳原文，测试用账号含密码轮换专用身份。正式 ABox 样例通过 `POST /api/companies/{company}/approvals` 发布并核对原件内容；图数据经 `graph-fixtures/import`、审批和活动索引读回。手工默认样例固定响应，切换手工 live 时需要明确配置。
- [ ] 重跑单测。新配置启动手工和自动化，重启两次计数不增。读回两类样例的 PDF、待审与已发布状态、文档向量及稳定图索引，随后运行任务 3 的登录和同源回归。记录模型路由发现结果。缺真实密钥时验证阻塞分支。
- [ ] 独立提交样例与初始化入口，提交信息 `feat: seed local test scenarios and model modes`。

### 任务 5 · 用例选择、资源复用与结果报告

**文件** · 新建 `tests/ontology/cases.toml`、`tests/ontology/runner.py`、`tests/ontology/runtime.py`、`tests/ontology/test_runner.py`、`deploy/ontology-wsl/test-runner.Dockerfile` 和 `deploy/ontology-wsl/ontology-tests`。修改 Compose，加入按需的 `test-runner` 服务和可写报告挂载。

**接口** · `Case(id, tags, roles, mode, scope, requires, entry, success)`。`scope` 取 `fixed` 或 `empty`。`select_cases(cases, *, ids, tags, roles, mode) -> list[SelectedCase]` 按输入查找并排序依赖。`SelectedCase` 保存用例与本轮实际角色，匹配的双角色用例按指定角色执行。`run_cases(selected, mode) -> RunReport`，生命周期包括准备、目标验证、执行、恢复与报告。

- [ ] 写 `test_fixed_runs_reuse_same_database_and_workspaces`、`test_only_empty_case_calls_provision`、`test_wrong_target_blocks_before_write`、`test_restore_failure_blocks_next_run`。对选择器覆盖未知 ID、依赖成环和模式冲突。断言两轮固定目标 ID 相等、错误目标业务写入数为 0、只有空环境用例调用临时创建。供应商选例的主要操作应只对供应商执行，跨租户负例的附加身份需在计划中列明。
- [ ] 运行 `uv run --project backend --locked python -m unittest discover -s tests/ontology -p test_runner.py -v`，确认新接口尚未通过。
- [ ] 实现 `list`、`plan`、`run`。`list/plan` 只读。普通执行持有 WSL 项目级锁，验证 `/api/test-ready` 的目标、应用数据库和企业 Workspace 身份后再写入。首次安装由启动入口补齐固定资源，后续普通用例复用。仅 `empty` 分支允许建立短期数据库与 Workspace，通过固定空环境域名验证，并核对归属清理。TrustGraph 支持的集合清理和禁用/撤销 Workspace 令牌分别记录，禁用不作为物理清除的证据。
- [ ] 实现作用域内基线恢复和报告。使用真实内容含本轮标记的 PDF，运行后先等待队列终态，再按登记资源做精确清理。若可信的逐项向量清理不可用，在固定 Workspace 内使用专有测试集合或由应用撤回以阻止召回，并分别记录物理残留。禁止清空共享库或固定 Workspace。写入 `reports/ontology/<run_id>/result.json` 与 `summary.md`，按通过/失败/阻塞和规定退出码汇总。
- [ ] 注册仅检查就绪与目标标识的 `smoke.fixed` 和 `smoke.empty`，第二项依赖任务 4 的空环境入口且在结束时清理。重跑选择与恢复单测，再执行 `./ontology-tests run --case smoke.fixed` 两次和 `./ontology-tests run --case smoke.empty` 一次，对照报告中实际目标与临时分配记录。
- [ ] 独立提交执行器、目录与报告，提交信息 `feat: add repeatable ontology test runner`。

### 任务 6 · 启动、权限、模板与 TBox 验收用例

**文件** · 新建 `tests/ontology/test_bootstrap_access.py`、`tests/ontology/test_templates_tbox.py`。修改 `tests/ontology/cases.toml` 和样例清单。

**接口** · 注册 `bootstrap.empty`、`bootstrap.interrupted`、`bootstrap.idempotent`、`auth.scope`、`auth.rotate`、`template.common`、`template.onboard`、`tbox.import`、`tbox.revision`。仅前两个用例使用 `scope=empty`。

- [ ] 用例先断言空库独立初始化和恢复、同一配置重启去重、密码变更前后的会话、超管切换与买供账号跨租户的 `401/403/404`。空环境状态、请求和报告都使用空环境域名。
- [ ] 模板用例以两家同类型独立企业、不同内容 PDF 形成共性。比较采纳/拒绝和重新提取结果。借用已准备的开户 Workspace，移除专属 Flow 触发 `422` 且无公司行，恢复 Flow 后应成功。模板提取会重算全角色 pending；执行前记录候选和最新发布基线，回收本轮开户记录后按登记差异恢复，核验未触及未知记录。
- [ ] TBox 用例覆盖新增/编辑、TTL/OWL 逐项采纳、拒绝含 DTD 的 OWL、过期草稿返回 409、逆向差异，在途任务使用原修订。先以另一企业的 import ID 验证访问失败，之后验证本企业操作正常。
- [ ] 从 WSL 执行 `./ontology-tests run --tag bootstrap` 及 `./ontology-tests run --case template.common --case template.onboard --case tbox.import`。再次运行模板用例，对比固定数据库与 Workspace 身份及恢复前后摘要一致。
- [ ] 独立提交这组用例，提交信息 `test: cover bootstrap access and template workflows`。

### 任务 7 · PDF、审核、正式检索与独立原文

**文件** · 新建 `tests/ontology/test_documents_search.py`。修改用例目录、样例和固定模型场景响应。

**接口** · 注册 `document.upload`、`document.preview_retry`、`document.sync_compat`、`abox.scoped_review`、`search.formal`、`search.original`、`live.extraction`、`live.formal_citation`。每条关联买方或卖方输入的测试实例。

- [ ] 买供各跑一份新合成 PDF，采购商至少有一页表格。通过业务接口核对在途原件字节、损坏文件错误、同任务 ID 的重试与相同字节的去重。模拟故障只触及自动化专属 Flow 或固定端点。断言仅文件名改动不产生新任务，本轮请求内容实际变化时产生新的任务 ID。
- [ ] ABox 用例断言筛选只提交当前文档的事实，待审事实的实际正式集合读回为零；分项和批量审批后读回并匹配引用页。同步上传与历史引用保持兼容。正式检索覆盖编号规范化、旧项超出历史窗口、分页与读回不一致的排除。
- [ ] 独立原文用例覆盖解析成功但抽取失败、授权后能检索、撤回后不可召回、跨企业原文不可访问。回收前核对任务和索引均已结束。live 用例仅在已配置生成模型下校验两类 PDF 的结构化抽取和证据引用。
- [ ] 执行 `./ontology-tests run --role supplier --tag document` 及 `./ontology-tests run --tag search`。以缺失模型配置执行 `./ontology-tests run --mode live --tag citation`，确认退出码 2 且未切换固定路由。配置已就绪时另跑真实模式并保留引用证据。
- [ ] 独立提交上传、审核和检索回归，提交信息 `test: cover document approval and evidence retrieval`。

### 任务 8 · 图版本、只读 Agent 与浏览器

**文件** · 新建 `tests/ontology/test_graph_agent.py`、`tests/ontology/test_browser.py`。修改用例目录、测试容器与合成证据配置。

**接口** · 注册 `graph.two_hop`、`graph.rollback`、`agent.read_only`、`browser.buyer`、`browser.supplier` 和 `live.graph_citation`。Chrome 使用命令行和 HTTPS 域名，不持有初始化凭据。

- [ ] 两角色用合成图验证两跳路径，引用恰属当前企业且包含正确文件和物理页。通过 CI 专用的现有两版索引测试 `POST /graph/index/{version}/activate`。记录活动版本，在可用和异常分支后实际读回并恢复；恢复失败阻塞后续用例。本组使用稳定关系样例，避免重复运行累积边并触及当前每企 20 条上限。
- [ ] Agent 用例断言只读查询返回工具摘要和来源，修改合同/删除订单时明确拒绝并留审计。使用同一自动化库和 scoped 正式集合快照核对业务数据未变化。
- [ ] 无头 Chrome 对买供分别通过 `ontology-auto.lvh.me` 登录，上传、预览、进入带文档筛选的 ABox，确认正式状态并打开 PDF，检查图谱与只读 Agent。在目录注册 `https.routing`，收录任务 3 的域名、证书和会话检查。失败留脱敏截图、分组路径和前置用例状态。
- [ ] 执行 `./ontology-tests run --case graph.rollback --case agent.read_only` 与 `./ontology-tests run --tag browser`。核对两角色的浏览器成功证据与 HTTPS 路径，真实模型按 `--mode live` 单独报告。
- [ ] 独立提交图与浏览器测试，提交信息 `test: cover graph rollback agent and browser flows`。

### 任务 9 · 安装 test-ontology、复验与本机切换

**文件** · 新建 `.agents/skills/test-ontology/SKILL.md`。更新 `deploy/ontology-wsl/README.md` 和报告示例。Codex 本机技能安装指向仓库内容，实际执行由同一 CLI 提供。

**接口** · `test-ontology` 对自然语言解析角色及功能，匹配目录中明确用例，执行 `ontology-tests plan`、`run` 并返回报告路径。显式「列出」只查目录，默认全量固定模式，显式选 live 才运行真实模型路径。

- [ ] 按 skill-creator 约定编写短入口。用「全量」「只测供应商上传及重试」「只列出图谱用例」「真实模型验证抽取及引用」四种请求验证目标用例、前置条件、是否执行与模型模式。对照 CLI 计划的 case ID 和最终报告。
- [ ] 在私有 Compose 网络候选上运行 `./ontology-tests run --all` 两次。核对固定数据库与 Workspace 的身份一致、新任务 ID 不同、每轮基线恢复、手工业务指纹一致、空环境用例独立分配。测资源峰值，记录 worker 内存、任务耗时和是否重启。
- [ ] 按本机发布流程归档镜像、配置示例及校验和，核对候选与现有 443 监听。切换单一宿主 443 入口并停止旧本体入口及仍在运行且确认无关的容器，保留旧配置和卷。候选预验和切换按服务键操作，禁止使用 `--remove-orphans`。失败时恢复原 443 部署。
- [ ] 用 Windows Chrome 在手工域名验超管和两类企业管理员登录及引用。容器内重跑固定自动化 HTTPS smoke，打开 `trustgraph.lvh.me` 验 Workbench 会话。确认不存在对旧 UAT SSH 转发的运行依赖。已配置真实模型时附实际测试报告，未配置时附阻塞证据。
- [ ] 独立提交 Skill 和使用说明，提交信息 `docs: add test-ontology skill and WSL runbook`。交付四个域名、实际容器表、报告位置、重跑用例 ID，以及是否实测真实模型。
