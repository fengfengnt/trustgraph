# 企业本体工作台 WSL 测试环境

WSL 使用 Compose 项目 `yunhezhiyuan-ontology`。前端入口、FastAPI、应用 worker、PostgreSQL、TrustGraph 和 Docling 均运行在 Docker 中。服务列表以仓库内的 Compose 文件为准。

| 入口 | 数据与用途 |
| --- | --- |
| [手工验收](https://ontology.lvh.me/) | 独立的 `ontology_manual` 和每家公司自己的 Workspace。 |
| [固定自动化](https://ontology-auto.lvh.me/) | 跨轮复用 `ontology_auto` 和固定 Workspace。 |
| [空环境验收](https://ontology-empty.lvh.me/) | 每条空环境用例独立分配一个临时数据库和两家 Workspace。 |
| [原版 TrustGraph Workbench](https://trustgraph.lvh.me/) | 调用 WSL 本机 TrustGraph；支持 HTTP 与 WebSocket。 |

## 初始化与更新账号

命令在 WSL Bash 的仓库目录 `deploy/ontology-wsl/` 执行。使用已构建的同版本前后端镜像，Tag 默认为 `wsl-test-rc`，本机发布使用对应版本的 `ONTOLOGY_VERSION`。证书目录默认是 `~/yunhezhiyuan/certs`，其中 `lvh.me.crt`、`lvh.me.key` 给入口，`local-ca.pem` 给探针和浏览器。

```bash
./ontology-wsl up manual
./ontology-wsl up auto
```

首次启动在 `~/yunhezhiyuan-ontology/test` 创建权限为 `0600` 的 `test-config.toml` 和密码文件。仅在本机 WSL 首次初始化时，启动脚本会用 [test-config.example.toml](test-config.example.toml) 末尾的 `[wsl_manual_initial_passwords]` 填入缺失的手工验收密码文件。已有配置和密码文件会保留，自动化账号仍使用随机初始密码。

启动手工环境并按下文启用本机 443 后，打开[企业本体工作台](https://ontology.lvh.me/)。新环境使用表中的账号和样例初始密码。已有环境使用私有运行目录内密码文件中的当前值。

| 角色 | 用户名 | 样例初始密码字段 | 私有运行目录内的密码文件 |
| --- | --- | --- | --- |
| 超级管理员 | `manual-admin` | `admin` | `secrets/manual-admin-password` |
| 采购商管理员 | `manual-buyer-admin` | `company` | `secrets/manual-company-password` |
| 供应商管理员 | `manual-supplier-admin` | `company` | `secrets/manual-company-password` |

日常修改账号或密码时，编辑 WSL 私有运行目录中的配置或密码文件，再运行相应环境的 `up`。更改密码会撤销对应账号的会话。样例密码仅用于绑定本机回环地址的手工验收入口。

启动空环境后，入口会在初始账号、Workspace 以及运行就绪检查完成后开放。已分配轮次的清理使用原 `run-id`。清理回执同时区分已停用的 Workspace、经确认未创建的 Workspace、已移除的活动集合和已验证的物理清除。

## 自动化

```bash
./ontology-tests list
./ontology-tests plan --all
./ontology-tests run --all
./ontology-tests plan --role supplier --case document.upload --case document.preview_retry
./ontology-tests run --role supplier --case document.upload --case document.preview_retry
./ontology-tests plan --mode live --tag citation
```

`list` 和 `plan` 用于查看目录、选例和前置条件。`run` 默认用固定模型。按需执行时可重复使用 `--case` 指定用例，或用 `--tag`、`--role` 筛选。结果写入仓库 `reports/ontology/<run_id>/` 下的 `result.json` 和 `summary.md`，退出码分别为通过 `0`、失败 `1`、环境阻塞 `2`。日常固定用例需要已初始化的自动化环境，执行前会核对就绪目标。临时创建只由空环境用例触发，测试进程访问业务 API 和 Chrome 页面时校验 HTTPS 证书与域名。

浏览器用例使用固定版本 Chrome for Testing 158.0.8127.36，优先复用随同版本发布的本地依赖镜像。首次缺少依赖镜像时，从本机发布缓存读取 ZIP 并核对 SHA-256。调整归档位置时，设置 `ONTOLOGY_TEST_CHROME_ARCHIVE` 指向对应 Linux x64 ZIP 文件。API 用例沿用轻量镜像。

Codex 可调用仓库技能 `$test-ontology`。它用同一个目录选例并调用上述入口，输出执行结果及报告。

固定自动化环境只安排测试运行器写入，人工验收使用手工入口。模板用例重算同类企业的待审候选，运行期间应避免使用自动化账号从其他客户端提交变更。

真实模型验证使用 `--mode live`，需要同一私有目录中的 `live-auto.toml` 及专用密钥文件。配置包含 HTTPS OpenAI 兼容 `base_url`、模型 `model` 和 `api_key_file`。配置文件权限为 `0600`，密钥文件权限为 `0400` 或 `0600`。模式只允许仓库登记的合成样例抽取和问答。执行后会尝试恢复并核对固定路由，恢复失败时报告会给出阻塞记录。

## 本机入口与制品

候选环境默认只在 Compose 私网内验证四个域名。宿主发布叠加 `compose.host.yaml`，绑定 `127.0.0.1:443`。确认旧入口已释放端口后，使用对应发布版本，设定 `ONTOLOGY_TEST_PUBLISH_HOST=1`。切换验证通过后，将 `ONTOLOGY_VERSION` 和 `ONTOLOGY_TEST_PUBLISH_HOST` 写入私有运行目录的 `compose.env`，后续初始化与测试会沿用发布版本及端口设置。如有自定义代理网段，`ONTOLOGY_TEST_PROXY_SUBNET`、`ONTOLOGY_TEST_PROXY_IP` 和 `ONTOLOGY_TEST_PROXY_DYNAMIC_RANGE` 要一并设置，动态地址池需避开入口固定地址。

本应用构建时使用锁定依赖的离线 wheels、后端业务文件与 SQL，以及前端 `npm run typecheck`、`npm run build` 得到的静态包。发布包包括镜像、路由和配置示例及 SHA-256。数据库卷、实际账号、会话、证书私钥和 TrustGraph 服务令牌留在 WSL。保留旧版入口和本地归档用于回退。
