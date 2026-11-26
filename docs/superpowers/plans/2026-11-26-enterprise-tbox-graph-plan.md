# 企业本体 TBox 关系图实施计划

> **执行技能：** 按任务使用 `superpowers:subagent-driven-development` 或 `superpowers:executing-plans`。用 `- [ ]` 跟踪步骤。

**目标**　在「企业本体 TBox」的关系图中查看和编辑类、关系及属性，图与目录共用企业 TBox。

**架构**　沿用 PostgreSQL 术语表、企业 API 和修订号。后端把语义结构与术语单项保存，前端以已保存数据派生关系图，并与目录共用编辑表单。

**技术栈**　FastAPI、Pydantic、psycopg、PostgreSQL、Umi Max、React、Ant Design、React Flow，沿用 WSL 固定测试运行器及其 Chrome CDP。

**设计依据**　[企业本体 TBox 关系图设计](../specs/2026-11-26-enterprise-tbox-graph-design.md)，提交 `dccb83ca`。

## 全局约束

- 首版编辑当前企业的 TBox。关系使用一组有方向的类端点，属性使用一个所属类和文本、日期或小数值类型。
- 从图或目录新建术语时由后端生成 `urn:yunhe:term:<术语 UUID>`。现有术语、OWL 导入和模板都沿用各自 IRI。
- 图和目录逐项保存，一次成功保存只增加一个 TBox 修订。关闭表单或移动节点只改变界面状态。
- OWL 导入和模板继续按术语合入。历史、导入及模板新术语的结构由用户在图或目录配置。ABox 与历史文档任务继续沿用原业务规则和快照。
- 验收只写入本机 WSL 固定测试环境，使用本次源码构建的前后端候选镜像。用 `deploy/ontology-wsl/README.md` 的 `ONTOLOGY_VERSION` 与 `./ontology-wsl up auto` 启动并核对目标。迁移验证使用独立数据库并先从旧版表结构和数据起步。
- 执行前核对工作区和暂存区。当前 `backend/main.py`、`backend/schema.sql`、`backend/tbox_imports.py` 和 `frontend/` 等已有工作尚未纳入 Git。必须从含有这些文件的实际工作区开始。若执行时基线仍未提交，先保留任务改动和验证结果，待基线提交范围确认后再做分任务提交。每次提交前用 `git diff --cached --name-status` 核对仅包含该任务。

## 文件职责

| 文件 | 职责 |
| --- | --- |
| `backend/schema.sql` | 为现有表增加结构字段、形状约束和同企业外键 |
| `backend/main.py` | 读取一致的术语和修订，处理单项写入、IRI 和事务校验 |
| `backend/tbox_imports.py` | 为撤回增加 TBox 引用保护，维持现有术语合入语义 |
| `frontend/src/knowledge.ts`、`frontend/src/pages/Workbench.tsx` | 维护企业工作区数据与保存、刷新入口 |
| `frontend/src/pages/TBoxEditor.tsx`、`frontend/src/pages/TBoxTermForm.tsx` | 页签、导入、详情和两个视图共用的术语表单 |
| `frontend/src/pages/TBoxGraph.tsx`、`frontend/src/pages/workbench.css` | 类节点、关系连线、属性展开及本地布局 |
| `frontend/package.json`、`frontend/package-lock.json` | 锁定图组件依赖 |
| `tests/ontology/test_tbox_graph.py`、`tests/ontology/test_templates_tbox.py`、`tests/ontology/cases.toml` | 工作区 API、兼容性、真实浏览器交互的固定用例 |

## 重点验证

1. 旧客户端改已有关系的名称时省略 `structure`，检查原连线仍在。任务一覆盖。
2. 从另一个企业拿来的类 UUID，或本企业内一个属性 UUID，均无法作为端点。任务一覆盖。
3. 两个编辑者从同一修订出发，后保存者的草稿可保留和核对，且数据库只有先保存者的改动。任务一、三覆盖。
4. 撤回导入时，如果类仍被保留的关系或属性引用，数据库保持原状；若同一批次也删除所有引用，可完成原子撤回。任务二覆盖。
5. 两条同向关系和自环均能在图中定位和编辑。移动节点或取消拖线后的表单时，修订号不变。任务三覆盖。

---

### 任务一　术语结构、稳定 IRI 和修订写入

**文件**　修改 `backend/schema.sql`、`backend/main.py`、`tests/ontology/cases.toml`。新建 `tests/ontology/test_tbox_graph.py`。

**对外契约**　`GET /api/companies/{company}` 增加 `tboxRevision: number`。已配置术语增加 `structure`，关系为 `{sourceClassId, targetClassId}`，属性为 `{ownerClassId, valueType}`，值类型是 `text`、`date`、`decimal`。未配置时省略该字段。`PUT /api/companies/{company}/terms/{term_id}` 接收同形状的 `structure` 及可选 `baseRevision`，沿用响应 `{tbox_revision: number}`。省略 `structure` 保留已有结构，显式 `null` 清空。IRI 可省略；同一请求使用同一 `term_id`。

- [ ] 注册 `tbox.graph_api`。实现 `tbox_graph_api(ctx: CaseContext) -> None`，通过正常 API 创建「采购订单」「供应商」「供货方」「订单金额」，用响应 `tbox_revision` 与读回的 `tboxRevision` 断言单项修订。验证关系和属性的结构准确。断言新建类的 IRI 等于 `f"urn:yunhe:term:{class_id}"`，重复相同 UUID 后仍仅一条词条；旧写入省略 `structure` 时保留已有关系，送 `null` 后清空。断言半条关系、错误值类型、非类 UUID 和跨企业 UUID 返回 `422`，旧修订、变更已有 IRI 或种类返回 `409`，读回完整数据与失败前相同。维护标记用 `database`，按 UUID 清理该用例创建的定义并在无外部写入时恢复原修订。
- [ ] 在 WSL 候选环境从 `deploy/ontology-wsl` 运行 `./ontology-tests run --case tbox.graph_api`。确认旧程序因缺少 `tboxRevision` 或自动 IRI 而失败，运行器退出 `1`。退出 `2` 时先诊断环境。
- [ ] 在 `schema.sql` 增加可空列 `source_class_id`、`target_class_id`、`owner_class_id`、`value_type`。关系两列成组，属性两列成组，类四列均空。`CHECK` 显式排除半填和未知值类型。三个类引用使用 `(company_id, class_id)` 指向 `(company_id, id)` 的复合外键，允许同一条删除语句移除一组相互引用的试验数据，由服务层验证实际种类。升级 SQL 可重复执行。在隔离数据库里用旧表和旧数据执行两次，确认旧定义和 IRI 保留且新列为空。
- [ ] 扩展 `main.py` 的 `Term` 请求模型、`workspace(company: str)` 和 `save_term(company: str, term_id: UUID, term: Term)`。在同一 SQL 查询快照读取修订与术语。保存先锁企业行再核对修订和端点，并区分缺省字段与 `null`。旧调用首次显式传入合法 IRI 仍可创建。已有词条的 `iri` 或 `kind` 改值时返回 `409`。过期修订返回 `409`，错误详情含 `code: "tbox_revision_conflict"` 和中文 `message`。成功事务更新术语和修订。已提交请求的旧修订重试可返回冲突，读回确认同一 UUID 只对应一条术语。
- [ ] 在 `backend/` 执行 `uv run --locked python -m unittest -v`。用本次候选镜像在同一 WSL 运行入口执行 `./ontology-tests run --case tbox.graph_api --case tbox.revision --case auth.scope`，确认退出 `0`、权限拒绝及在途任务旧快照断言通过。
- [ ] 基线已明确时提交 `feat: persist enterprise TBox relationships and attributes`，只包含本任务文件。

### 任务二　导入和撤回兼容性

**文件**　修改 `backend/tbox_imports.py`、`tests/ontology/test_tbox_graph.py`、`tests/ontology/test_templates_tbox.py`、`tests/ontology/cases.toml`。

**接口**　复用任务一的结构字段和修订。沿用 `tbox-imports` 预览、采纳、撤回接口及模板开户接口。

- [ ] 注册 `tbox.graph_import`，实现 `tbox_graph_import(ctx: CaseContext) -> None`。断言导入已有 IRI 的名称更新后图结构仍在，且导入备注提示 `rdfs:domain` / `rdfs:range`。用隔离数据库种入当前修订的撤回草稿，再走 HTTP 采纳入口验证两种情况。删除仍被保留词条引用的类时返回 `409`，提示先解除引用，且草稿和修订未变；移除整批内部互相引用的术语时成功。种入草稿使测试能直接验证引用保护，已有 `tbox.revision` 用例继续覆盖常规撤回预览与过期路径。在 `template_onboard(ctx: CaseContext)` 的既有断言覆盖模板 IRI 和新词条的空结构。
- [ ] 在 WSL 用任务一候选镜像执行 `./ontology-tests run --case tbox.graph_import`。确认未加引用提示时撤回用例失败。
- [ ] 修改 `tbox_imports.py` 的 `apply(company, import_id, selection, user)`。持有原有企业修订锁时，检查待删除类是否被同企业且本次保留的词条引用。有引用时返回 `409` 和「类已被 TBox 关系或属性引用，请先解除引用」。保留现有事实和在途任务检查、整批删除和按 IRI 更新规则。模板开户沿用原有术语写入字段。
- [ ] 在 `backend/` 执行 `uv run --locked python -m unittest -v`，在本机 WSL 执行 `./ontology-tests run --case tbox.graph_import --case tbox.import --case tbox.revision --case template.onboard`。确认退出 `0` 且用例恢复自身测试数据。
- [ ] 基线已明确时提交 `fix: retain TBox structure during import and reversal`，只包含本任务新增改动。

### 任务三　关系图页签和共用编辑器

**文件**　按文件职责修改 `frontend/` 的既有文件，新建 `TBoxTermForm.tsx` 和 `TBoxGraph.tsx`。扩展 `tests/ontology/test_tbox_graph.py`、`tests/ontology/cases.toml`。

**接口**　在 `knowledge.ts` 导出 `TermStructure = {sourceClassId: string; targetClassId: string} | {ownerClassId: string; valueType: 'text' | 'date' | 'decimal'}`。`Term` 增加可选 `structure`，`TermDraft` 为省略 `iri` 后可自带原 IRI 的 `Term`，且 `structure` 可显式传 `null`。`saveTerm(term: TermDraft, baseRevision: number): Promise<void>` 调用任务一接口后刷新。`TBoxTermForm` 接收 `term: TermDraft`、`terms: Term[]`、`onSave(term): Promise<void>`、`onCancel(): void`。`TBoxGraph` 接收 `terms: Term[]`，向编辑器发出选中术语 UUID 或 `{sourceClassId, targetClassId}`，不直接写入 API。

- [ ] 注册带 `browser` 标签的 `tbox.graph_browser`。`tbox_graph_browser(ctx: CaseContext) -> None` 复用 `test_browser.py` 的 `_chrome`、`DevTools` 和 `BrowserSession`，从「关系图」新建类并用真实指针拖线。断言弹窗起终点预填、已有未连线术语可挂接、取消不升修订、保存并刷新后图和目录一致。通过选择器创建平行边和自环，检查每条独立可点。展开属性并从图中新建、挂接或解除，核对值类型及旧 IRI。模拟第二会话先保存后验证草稿仍在且未覆盖新数据。用有权访问两家企业的账号切换企业，核对没有沿用上一家草稿或节点。移动节点后核对修订号。用例只清理自身 UUID 并记录失败截图。
- [ ] 在 WSL 用任务二候选镜像执行 `./ontology-tests run --case tbox.graph_browser`，确认旧 UI 因没有「关系图」页签而失败。
- [ ] 从 `frontend/` 执行 `npm install --save-exact @xyflow/react@13.0.3` 并锁定依赖。复用 React Flow 的节点、连线事件、选择和拖动。在 `TBoxGraph.tsx` 用类 UUID 构造节点、关系 UUID 构造持久化边，给平行边、自环提供独立路径和可点击标签。使用稳定的初始排列，位置保留在当前企业的画布状态。拖线事件先打开编辑表单，保存成功后由读回数据生成边。[React Flow 连线 API](https://reactflow.dev/api-reference/react-flow#connection-events) · [键盘可访问性](https://reactflow.dev/learn/advanced-use/accessibility)
- [ ] 在 `TBoxEditor.tsx` 新增「目录」「关系图」页签，保留导入入口。两边用 `TBoxTermForm` 编辑字段并复用 `saveTerm`。现有术语的种类和 IRI 只读，允许复制 IRI；新建时省略 IRI。关系表单可从未连线关系选用或者新建，方向可通过选择器操作。属性详情支持展开、挂接未挂接词条或新建、编辑类型及解除。解除时传 `structure: null`。保留已保存项的选中状态；切换企业重置编辑会话。
- [ ] 在 `Workbench.tsx` 及 `knowledge.ts` 接入已读修订。打开表单时记下修订，保存重试复用原草稿 UUID。收到 `tbox_revision_conflict` 时刷新当前企业数据，保留草稿并显示服务器端的当前定义和用户输入，在用户核对后允许再次保存。写入失败保留草稿；写入成功但读回失败时显示已保存并提供重新读取入口。保存请求发出后禁用重复提交。通过 `workbench.css` 复用现有布局样式，检查窄屏详情和画布可达。
- [ ] 在 `frontend/` 执行 `npm run typecheck`、`npm run build`。在 WSL 用最终候选镜像执行 `./ontology-tests run --case tbox.graph_api --case tbox.graph_import --case tbox.graph_browser --case tbox.revision --case template.onboard`，确认退出 `0`。核对 Chrome 记录包含持久化回读、取消、布局、冲突和企业切换，确认测试数据已恢复。
- [ ] 基线已明确时提交 `feat: add enterprise TBox graph editor`，只包含本任务新增改动。
