# 企业本体知识试点

PostgreSQL 管理公司 TBox、上传的 PDF、抽取的 ABox、审核与发布状态。PDF 按页提取文字，TrustGraph 的生成模型根据当时的 TBox 生成候选，服务校验引用确实存在于相应页面。待审事实只保存在 PostgreSQL。审核结果提交后，通过 TrustGraph 批量接口写入本公司独立工作空间的集合，读回核对后标记为已发布。发布失败可以重试，重复请求使用同一事实标识。

问答通过 SPARQL 读取已发布集合，并与 PostgreSQL 中的已发布事实逐项核对。生成模型只接收核对通过的事实，返回的引用标识由后端换成原文件、页码和片段。

## 运行

1. 准备 PostgreSQL 和可用的 TrustGraph 工作区、工作流、集合及该工作区的 writer API Key。复制 `.env.example` 为 `.env`，填写实际连接信息。当前验收环境用 SSH 转发访问 UAT 上的 PostgreSQL 和试点网关。
2. 先在 `frontend/` 执行 `npm ci`、`npm run build`，再在本目录执行下列命令。

```sh
uv sync --locked
uv run --locked --env-file .env python -m uvicorn main:app --host 127.0.0.1 --port 8000 --ws none
```

启动时会创建表结构和采购商、供应商两家验收租户。首次运行后，在另一个终端打开 `backend/`，通过交互提示输入各账号的密码。

```sh
uv run --locked --env-file .env python create_user.py buyer-admin "采购商管理员" --company buyer
uv run --locked --env-file .env python create_user.py supplier-admin "供应商管理员" --company supplier
uv run --locked --env-file .env python create_user.py platform-admin "平台超级管理员" --platform-admin
```

打开 [企业本体工作台](http://127.0.0.1:8000/) 登录。公司管理员绑定一家公司。超级管理员从顶部「切换公司」选择工作区。后端逐次校验公司权限，PDF 下载也要求有效会话。密码使用加盐 scrypt，数据库保存会话令牌的哈希，会话八小时后过期。

### 通用模板和企业初始化

1. 超级管理员在左侧打开「通用模板」，分别选择「采购商模板」和「供应商模板」并点击「提取共性」。当前规则要求至少两家同类型企业匹配。TBox 按类型和规范化名称匹配，继承的模板条目不重复计数。ABox 以本体类、属性或关系、主体和值匹配，要求证据来自不同 PDF，并且相应事实已审核发布。
2. 审核页面显示待审核、已采纳和已拒绝项。采纳和拒绝均关联审核账号及时间。拒绝项可追溯，后续提取会排除。点击「发布模板」生成该类型的不可变版本，版本内容仅包含已采纳的条目和事实。
3. 初始化公司前，准备其独立的 TrustGraph 工作空间、工作流、集合和工作空间 writer 密钥。按公司标识设置连接参数，例如 `buyer-harbor` 对应 `TRUSTGRAPH_BUYER_HARBOR_*`，参照 `.env.example`。重启后端后，在已发布模板下填写公司标识和名称并点击「用此版本初始化公司」。沿用上面的 `create_user.py --company` 流程创建管理员账号。
4. 开户事务记录模板版本并复制 TBox。通用 ABox 通过所采用的版本显示在企业「ABox 审核」页的「模板参考 ABox」，模板中不携带原租户 PDF、文件名、页码或片段。企业管理员上传本公司材料并审核发布后，问答才可引用该公司的材料。

### UAT 试点依赖

- PostgreSQL 16 使用独立容器、数据库和数据卷，入口仅绑定 UAT 的 `127.0.0.1:55432`。
- TrustGraph 使用 `ontology-buyer-pilot` 和 `ontology-supplier-pilot` 两个工作空间，各自拥有 `pilot` 工作流、`approved` 集合和独立的工作空间 writer 密钥。
- 模板初始化的采购商「海岚采购」使用 `ontology-buyer-harbor-pilot`，拥有同样独立的工作流、集合及密钥。
- `pilot-gateway.compose.yaml` 使用 2.11.7 镜像启动隔离网关，绑定 UAT 的 `127.0.0.1:18088`。部署时将仓库中的 `trustgraph-flow/trustgraph/gateway/endpoint/manager.py` 复制为 Compose 同目录的 `gateway-manager.py`，通过只读挂载启用批量接口的请求头认证。原有 Workbench 继续使用自己的网关。

### P0.1 资料处理任务

在 `/api/companies/{company}/document-jobs` 提交 multipart `file`，返回 HTTP 202 和任务 ID。列表支持 `offset`，详情路径为 `/{job_id}`，失败后通过 `POST /{job_id}/retry` 创建同一任务的新尝试。按企业、文件 SHA-256 和 TBox 版本去重。任务原件通过 `GET /{job_id}/source` 在企业鉴权后预览。既有同步上传和原 PDF 引用链接继续可用。

1. 在已启用资料库的企业 TrustGraph Workspace 中，准备 `ontology-docling-staging` Collection。把 [解析蓝图](docling-parse-flow.json) 保存为 `flow-blueprint` 配置 `ontology-docling-parse`，由该蓝图启动同名 Flow。企业服务账号需要 Librarian 读写权限。
2. 用 `trustgraph-docling:2.11.7` 镜像运行 [隔离解析 worker](docling_job_worker.py)，例如用只读挂载脚本、`python /挂载路径/docling_job_worker.py --pubsub-backend rabbitmq --rabbitmq-host rabbitmq` 启动。沿用 UAT RabbitMQ 的受限连接设置和 Docling 离线模型设置。它注册 `ontology-docling-jobs` 处理器，仅消费上述隔离 Flow 的输入。调试时如有请求在途，先等结果或确认队列结束，再停止 Flow。
3. 启动已包含任务表迁移的 API，再用同一份私有后端配置运行应用任务 worker。

```sh
uv run --locked --env-file .env python -m document_worker
```

Docling 将页面、文本块与表格解析结果写回 Librarian，最后写入当前尝试的成功或失败结果文档。HTTP 202 或 Librarian 任务条目表示已受理。应用 worker 以结果文档推进状态，超时可显式重试，旧尝试的结果不能覆盖新尝试。解析成功保存原件和段落；后续抽取以独立状态保存候选，抽取失败可通过 `POST /{job_id}/retry-extraction` 重试。正式 Collection 仍由既有审批接口写入和读回核对。

试点限制为 8 MB、8 页及 24000 字符，每页输出一个文本块。表格以文本单元格数组返回。资料库作业、页面结果、原 PDF 与候选事实均沿用公司权限边界。

### 正式知识搜索与原文检索

- `GET /api/companies/{company}/facts/search` 支持 `identifierType=contract|order`、`identifier`、`q` 和 `cursor`。现有 `POST /questions` 可附同一组编号过滤。发布时维护编号投影，启用前运行 `python -m facts_search --company <公司标识>` 回填。按企业的新增 IRI 映射用 `FACT_IDENTIFIER_MAPPINGS` 对象配置，字段为 `version`、`classes`、`properties`，后两者以 IRI 映射到编号类型。
- `DOCUMENT_JOBS_COMPANIES` 控制资料库提交及重试。启用 `DOCUMENT_SEARCH_COMPANIES` 前，给对应企业配置独立的 `ontology-document-search` 集合，并通过 [文档索引蓝图](document-index-flow.json) 启动 `ontology-document-index`。功能开关的公司标识用空格分隔。原文先由管理员明确授权，索引就绪后才检索。撤回即时通过 PostgreSQL 状态阻断返回，后端不会把原文搜索结果当作正式 ABox。
- 「企业本体 TBox」支持导入命名类、对象属性、数据属性和标签/定义。差异草稿须在其基础修订上确认。「通用模板」开户须通过当前工作空间 Flow、集合和连接权限校验。

### 隔离图谱与只读 Agent

只在专用验收企业设置 `GRAPH_ENABLED_COMPANIES` 和 `GRAPH_FIXTURE_COMPANIES`。样例经 `POST /api/companies/{company}/graph-fixtures/import` 进入已有 ABox 待审，正式发布后应用 worker 构建独立图索引版本。实体以企业、类型和业务键定标识，关系回查已审核发布的事实和原件页。图索引、局部关系、图谱问答及只读 Agent 均以本企业活动版本和权威事实为准。Agent 会留审计记录，工具种类只包含正式知识和图关系读取。

### 验证范围

使用合成采购合同 `ORBIT-7431`，供应商为 Cedar Lantern Supplies，采购 37 台笔记本电脑。抽取前保存 TBox，验证审核前不可检索、发布失败可重试、审核发布后返回原文片段和可打开的 PDF。

```sh
uv run --locked python -m unittest -v
```

试点工作台及 API 只绑定本机。PDF 限 8 MB、8 页、24000 字符并要求文字层。当前问答在小规模集合中使用已通过 SPARQL 查到的事实。登录使用应用独立账号。
