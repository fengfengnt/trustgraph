---
name: test-ontology
description: 在云鹤智元企业本体工作台的本机 WSL 环境中，根据自然语言列出、规划或执行已注册的本体自动化用例，并返回实测报告。适用于全量、按角色或功能筛选、显式指定真实模型的测试请求。
---

# 本体自动化测试

从含有 `tests/ontology/cases.toml` 的工作台仓库进入 `deploy/ontology-wsl/`，在本机 WSL 使用 `./ontology-tests`。执行入口负责 Docker 编排、目标校验和恢复。

1. 用 `./ontology-tests list` 读目录。按 `id`、`title`、`tags`、`roles`、`mode` 和 `success` 匹配请求。角色对应采购商 `buyer`、供应商 `supplier`、平台超管 `platform`。定向执行使用可重复的 `--case` 指定确切用例，按需加 `--role`。请求中的功能没有匹配用例时，指出缺项，等用户调整范围后再执行。
2. 「只列出」到读目录为止，返回匹配的用例 ID 和功能。「只看计划」执行 `plan`，返回用例 ID、实际角色、`scope` 和 `requires`。两个命令都只读目录。
3. 执行请求先运行 `./ontology-tests plan`，确认所选用例、角色及自动纳入的前置用例，再用相同选择参数运行 `./ontology-tests run`。全量使用 `--all`，定向执行使用匹配出的选择参数。

| 请求 | 选择和动作 |
| --- | --- |
| 全量 | `./ontology-tests plan --all`，随后 `./ontology-tests run --all`，默认使用固定模型响应。 |
| 只测供应商上传及重试 | 在目录中分别匹配上传、重试用例，将相应 ID 与 `--role supplier` 传给 `plan` 和 `run`。 |
| 只列出图谱用例 | 从 `./ontology-tests list` 输出筛出图谱用例并返回。 |
| 真实模型验证抽取及引用 | 在目录中匹配对应的 `live` 用例，将相应 ID 与 `--mode live` 传给 `plan` 和 `run`。 |

只有用户明确选真实模型时才传 `--mode live`。真实模型限于已配置的测试模型和目录中的合成资料抽取、证据问答。若模型配置缺失，如实报告环境阻塞及实际证据。

固定作用域使用 `https://ontology-auto.lvh.me/`，包含企业图谱和 Agent 用例。只有 `scope = "empty"` 的用例使用 `https://ontology-empty.lvh.me/` 及临时数据库和 Workspace。原版 TrustGraph Workbench 的路由检查使用 `https://trustgraph.lvh.me/`。业务 HTTPS 校验证书和主机名。手工入口 `https://ontology.lvh.me/` 独立于自动化。

根据实际退出码和报告反馈通过 `0`、失败 `1`、环境阻塞 `2`。报告同时出现失败与阻塞时，逐项说明。给出实际模式、所选用例 ID、结果、`result.json` 和同目录 `summary.md` 的实际路径。若未生成报告，给出安全的阻塞摘要。仅引用脱敏信息，凭据留在项目私有配置中。
