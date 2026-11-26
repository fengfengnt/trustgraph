# 从企业资料构建 TBox 实施计划

> 使用 superpowers:executing-plans 在当前聊天里按顺序完成任务。

**目标**：从企业 PDF 提取待审核 TBox 定义，支持逐项确认、驳回和合并，再供后续 ABox 抽取使用。

**架构**：复用 PostgreSQL 企业权限和 Docling 解析队列，按用途区分 TBox 与 ABox 任务。独立维护企业提取批次及候选，审核在企业事务中提交。React 工作台增加资料和审核两个页签。

**技术**：Python、FastAPI、psycopg、TrustGraph、React、Ant Design。

**设计**：[从企业资料构建 TBox](../specs/2026-11-26-tbox-from-enterprise-documents-design.md)。

## 共同约束

- 现有企业正式 TBox 为底稿，PDF 单份最多 8 MB、8 页。按文件调用模型，汇总同批候选及原文依据。
- 新词条 IRI 格式为 `urn:yunhe:term:<UUID>`。合并沿用正式词条的 IRI。
- 后续 ABox 任务固定使用提交时的正式 TBox 快照，包括可用的结构字段。
- 实施范围为当前工作区与开发验证。沿用当前 `dev-fengfeng` 检出。

## 审查重点

- 同一 PDF 用于两种抽取时，解析记录按用途隔离，TBox 导入不会启动 ABox。
- 模型返回伪造原文、未知 IRI 或无效结构时，只持久化符合约束且可核对的候选。
- 两名审核人并发审核，正式词条和修订最多写一次。过期对照要重新读取。
- 类合并后，关系和属性的候选结构及可用相似项即时反映正式类。已驳回或已删除的类不能成为正式引用。
- 新旧 ABox 任务可同时运行，历史无结构词条与在途快照仍可使用。

## 任务一：提取、解析与批次

- [x] 在 `backend/test_tbox_documents.py` 写候选证据、引用、同批去重、权限与批次状态测试。先运行 `python -m unittest discover -s backend -p test_tbox_documents.py` 并观察功能缺失。
- [x] 在 `backend/schema.sql` 增加用途、企业批次和候选。复用 `document_jobs.py` 的上传及重试逻辑，并在 `document_worker.py` 区分 TBox 解析和 ABox 抽取。批次只认所属企业且已解析的文档。
- [x] 在 `backend/tbox_extraction.py` 实现 `extract_batch(model, terms, documents)`，验证证据页，合并重复候选并解析结构引用。模型相似建议以同企业同类型 IRI 校验。以 `tbox_documents.py` 批次路由和带租约的 worker 提交结果。
- [x] 运行后端测试，使用隔离 PostgreSQL 验证迁移、批次成功/失败/重试及 PDF 用途隔离。

## 任务二：审核、合并及修订

- [x] 补充 PostgreSQL 测试，验证过期对照、重复请求、候选类合并后的关系与属性、同名去重，以及跨企业权限。
- [x] 在 `backend/tbox_documents.py` 暴露批次详情和单项审核。审核命令支持保存定义、确认新增、驳回、合并。定义变更按候选版本防止覆盖。使用正式 TBox 修订和候选版本核对合并对照。在事务中检查结构、冲突、状态与依赖，回传已更新详情。
- [x] 通过 `backend/tbox_terms.py` 共用术语持久化。类映射由已审核候选解析，详情重算结构和相似项。确认新增增加修订，纯合并保留现有修订。
- [x] 合并类时记录已确认的相似名称。后续提取直接复用无歧义的正式类。用新一批资料测试同名类不会再次出现。
- [x] 运行权限、审核和历史导入回归。

## 任务三：宽列表工作台

- [x] 在 `frontend/src/knowledge.ts` 定义批次、文件、候选和审核 API 类型。
- [x] 在 `frontend/src/pages/TBoxDocuments.tsx` 实现资料上传、历史批次、解析重试与选择提交。在 `TBoxCandidateReview.tsx` 实现固定操作列、默认待审核、类型筛选、完整 IRI、定义行内编辑、原文与相似项展开。成功后更新候选并刷新企业 TBox。类详情显示相似名称。
- [x] 在 `frontend/src/pages/Workbench.tsx` 增加菜单，保持切换企业隔离。在 Chrome 验证筛选、编辑、合并和确认。用集成测试验证重试。

## 任务四：ABox 快照与回归

- [x] 增加结构化抽取测试，验证类别归属与关系方向约束及旧快照兼容。
- [x] 用 `backend/tbox_terms.py` 的快照读取替换异步和直接上传路径的旧投影。ABox 抽取收到已确认的定义及类型约束。
- [x] 运行后端完整回归、前端 typecheck 和 build，执行整分支审查，修复会影响验收的问题。

## 实施记录

- 类合并新增相似名称时更新 TBox 修订，便于后续任务读到新词汇。关系和属性合并保留原修订。已确认名称发生歧义时保留候选供人工审核。
- 同名候选优先解析同一文件中的类，跨文件只引用全批唯一的候选类。
- 已用隔离 PostgreSQL 验证旧库迁移、重复审批、重试、引用映射和 ABox 修订。已用 Chrome 验证工作台流程，PDF 解析和模型使用测试输出。固定及真实模型适配器的本地测试保留已有的合成资料边界。
