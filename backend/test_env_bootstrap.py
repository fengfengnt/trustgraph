"""Private Compose entry points for the WSL ontology test environments."""

import argparse
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import re
import secrets
import ssl
import sys
import tempfile
import tomllib
from urllib.parse import urlsplit

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

SOURCE = Path(__file__).resolve().parent
sys.path.insert(0, str(SOURCE.parent / "tests" / "ontology"))

from fixtures import FIXTURE_IDS, MANIFEST, FixtureBlocked, ensure_fixtures, require_live_mode
from test_env_config import AdminConfig, CompanyConfig, LaneConfig, ORIGINS, _private_text, load_config
from test_env_init import sync_identities
from test_env_trustgraph import (
    COLLECTIONS, GATEWAY_URL, PILOT_FLOW, _Gateway, _blueprints, _read_token, _writer_name,
    ensure_workspace, probe_workspace,
)


LIVE_FLOW = "ontology-live"


@dataclass(frozen=True)
class LiveCredentials:
    base_url: str
    model: str
    api_key: str = field(repr=False)


def live_credentials(state, lane):
    try:
        data = tomllib.loads(_private_text(state / f"live-{lane}.toml", "真实模型配置", {0o600}))
        if set(data) != {"base_url", "model", "api_key_file"}:
            raise ValueError()
        endpoint = urlsplit(data["base_url"])
        if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password
                or endpoint.query or endpoint.fragment or any(char.isspace() for char in data["base_url"])):
            raise ValueError()
        if not re.fullmatch(r"[A-Za-z0-9._:/-]{1,150}", data["model"]) or data["model"] == "ontology-fixed":
            raise ValueError()
        key_path = (state / data["api_key_file"]).resolve()
        if not key_path.is_relative_to(state.resolve()):
            raise ValueError()
        key = _private_text(key_path, "真实模型密钥", {0o400, 0o600}).removesuffix("\n")
        if not key or any(char.isspace() or not char.isprintable() for char in key):
            raise ValueError()
        return LiveCredentials(data["base_url"].rstrip("/"), data["model"], key)
    except (OSError, ValueError, KeyError, TypeError):
        raise FixtureBlocked(f"{lane} 缺少有效的专用真实模型配置") from None


def atomic_write(path, content, mode=0o600):
    if path.is_file() and path.read_text(encoding="utf-8") == content and path.stat().st_mode & 0o777 == mode:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as stream:
        pending = Path(stream.name)
        stream.write(content)
    try:
        pending.chmod(mode)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def write_env(path, environment):
    if any("\n" in value or "\r" in value for value in environment.values()):
        raise FixtureBlocked("运行配置值包含换行")
    atomic_write(path, "".join(f"{key}={value}\n" for key, value in environment.items()))


def read_env(path):
    text = _private_text(path, "本地运行配置", {0o600})
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


def install_example(state):
    path = state / "test-config.toml"
    if path.exists():
        return
    example = (SOURCE.parent / "deploy/ontology-wsl/test-config.example.toml").read_text(encoding="utf-8")
    example, _, initial_passwords_toml = example.partition("\n[wsl_manual_initial_passwords]\n")
    initial_passwords = {}
    if initial_passwords_toml and "wsl" in platform.release().lower():
        defaults = tomllib.loads(initial_passwords_toml)
        for account in ("admin", "company"):
            password = defaults.get(account)
            if (not isinstance(password, str) or not 12 <= len(password) <= 128
                    or not password.strip() or any(char in password for char in "\r\n\0")):
                raise FixtureBlocked("WSL 手工验收初始密码必须为 12 至 128 个字符且不能换行")
            initial_passwords[f"secrets/manual-{account}-password"] = password
    for lane in ("manual", "auto"):
        for role, role_name in (("buyer", "采购商"), ("supplier", "供应商")):
            ident = f"{lane}-{role}-peer"
            example += f'''
[[{lane}.companies]]
id = "{ident}"
name = "合成共性样例{role_name}"
kind = "{role}"
workspace = "{ident}"

[[{lane}.companies.admins]]
username = "{ident}-admin"
display_name = "共性样例{role_name}管理员"
password_file = "secrets/{ident}-password"
'''
            if lane == "auto" and role == "buyer":
                example += '''
[[auto.companies.admins]]
username = "auto-buyer-rotation"
display_name = "改密验收专用账号"
password_file = "secrets/auto-buyer-rotation-password"
'''
    (state / "secrets").mkdir(mode=0o700, exist_ok=True)
    for reference in re.findall(r'password_file\s*=\s*"(secrets/[a-z0-9-]+)"', example):
        secret = state / reference
        if not secret.exists():
            password = initial_passwords.get(reference) or secrets.token_urlsafe(32)
            atomic_write(secret, password + "\n")
    atomic_write(path, example)


def fixed_targets(settings):
    selected = {}
    for role in ("buyer", "supplier"):
        companies = [company for company in settings.companies if company.kind == role]
        if len(companies) < 2:
            raise FixtureBlocked(f"{settings.lane} 需要两家独立的 {role} 样例企业")
        selected[role + "-primary"], selected[role + "-peer"] = companies[:2]
    return selected


def empty_settings(state, run_id, *, create=False, cleanup=False):
    if not run_id or not re.fullmatch(r"[a-z0-9][a-z0-9_]{0,31}", run_id):
        raise FixtureBlocked("空环境需要 1 至 32 位小写字母、数字或下划线的 run-id")
    directory = state / "empty"
    identity = directory / "run-id"
    if (state / f"empty-cleanup-{run_id}.json").exists():
        raise FixtureBlocked("该空环境轮次已清理，请使用新的 run-id")
    if identity.exists():
        if identity.read_text(encoding="utf-8").strip() != run_id:
            raise FixtureBlocked("空环境入口已绑定另一轮测试")
    elif not create:
        raise FixtureBlocked("未找到空环境轮次的私有归属记录")
    else:
        directory.mkdir(mode=0o755, exist_ok=True)
        atomic_write(identity, run_id + "\n")
    passwords = {}
    for key in ("platform", "buyer", "supplier"):
        path = directory / f"{key}-password"
        if create and not path.exists():
            atomic_write(path, secrets.token_urlsafe(32) + "\n")
        passwords[key] = ("" if cleanup and not path.exists()
                          else _private_text(path, "空环境账号密码", {0o600}).removesuffix("\n"))
    suffix = sha256(run_id.encode()).hexdigest()[:12]
    companies = tuple(
        CompanyConfig(f"empty-{role}", f"空环境{role}", role, f"empty-{suffix}-{role}",
                      (AdminConfig(f"empty-{role}-admin", "空环境企业管理员", passwords[role]),))
        for role in ("buyer", "supplier")
    )
    settings = LaneConfig("empty", ORIGINS["empty"], f"ontology_empty_{run_id}",
                          AdminConfig("empty-admin", "空环境平台管理员", passwords["platform"]), companies)
    if create:
        if allocation(state, settings, create=True)["cleaning"]:
            raise FixtureBlocked("此空环境轮次正等待清理")
    return settings


def save_allocation(state, record):
    atomic_write(state / "empty" / "allocation.json", json.dumps(record, sort_keys=True) + "\n")


def allocation(state, settings, *, create=False):
    if settings.lane != "empty":
        raise FixtureBlocked("只能处理临时空环境的归属")
    path = state / "empty" / "allocation.json"
    expected = {"database_id": settings.database,
                "workspace_plan": {company.id: company.workspace for company in settings.companies}}
    if not path.exists() and create:
        save_allocation(state, {**expected, "allocation_id": secrets.token_hex(16), "workspace_claims": [],
                                "role_intent": False, "database_intent": False,
                                "cleaning": False, "database_dropped": False, "role_dropped": False,
                                "workspaces": {}})
    record = json.loads(_private_text(path, "空环境归属记录", {0o600}))
    if any(record.get(key) != value for key, value in expected.items()):
        raise FixtureBlocked("空环境归属记录与当前轮次不匹配")
    return record


def empty_pg_scope(conn, settings, record):
    name = settings.database
    role = conn.execute("SELECT shobj_description(oid,'pg_authid') FROM pg_roles WHERE rolname=%s", (name,)).fetchone()
    database = conn.execute("SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s", (name,)).fetchone()
    if (role and (not record["role_intent"] or role != (postgres_owner(settings, record),))
            or database and (not record["database_intent"] or database != (name,) or not role)
            or role and record["role_dropped"] or database and record["database_dropped"]):
        raise FixtureBlocked("同名 PostgreSQL 对象的所有权与空环境轮次不匹配")
    return bool(role), bool(database)


def postgres_owner(settings, record):
    return f"ontology-test:{settings.database}:{record['allocation_id']}"


def empty_database(state, settings, secrets_env):
    record = allocation(state, settings)
    if record["cleaning"]:
        raise FixtureBlocked("此空环境轮次正等待清理")
    directory = state / "empty"
    password_file = directory / "database-password"
    if not password_file.exists():
        atomic_write(password_file, secrets.token_hex(24) + "\n")
    password = _private_text(password_file, "空环境数据库密码", {0o600}).strip()
    name = sql.Identifier(settings.database)
    with postgres_admin(secrets_env) as conn:
        role, database = empty_pg_scope(conn, settings, record)
        if role:
            with psycopg.connect(host="postgres", dbname="postgres", user=settings.database,
                                 password=password, connect_timeout=5):
                pass
        else:
            record["role_intent"] = True
            save_allocation(state, record)
            with conn.transaction():
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(name, sql.Literal(password)))
                conn.execute(sql.SQL("COMMENT ON ROLE {} IS {}").format(
                    name, sql.Literal(postgres_owner(settings, record))))
        if not database:
            record["database_intent"] = True
            save_allocation(state, record)
            conn.execute(sql.SQL("CREATE DATABASE {} OWNER {} TEMPLATE template0").format(name, name))
        conn.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(name))
    return password


def postgres_admin(secrets_env):
    return psycopg.connect(host="postgres", dbname="postgres", user="postgres",
                           password=secrets_env["ONTOLOGY_POSTGRES_PASSWORD"], connect_timeout=5, autocommit=True)


def binding_probe(binding):
    result = probe_workspace(binding)
    if not result.ready:
        raise FixtureBlocked(f"{binding.company_id} Workspace 探针失败 ({', '.join(result.failures)})")


def claim_workspace(state, settings, company):
    record = allocation(state, settings)
    if company.workspace in record["workspace_claims"]:
        return
    system = _Gateway(GATEWAY_URL, _read_token(state / "trustgraph-admin-token"))
    known = system.post("iam", "list-workspaces").get("workspaces") or []
    if any(item["id"] == company.workspace for item in known):
        raise FixtureBlocked("同名 TrustGraph Workspace 已存在，不能接管")
    record["workspace_claims"].append(company.workspace)
    save_allocation(state, record)


def setup_fixed(state, settings):
    targets = fixed_targets(settings) if settings.lane != "empty" else {}
    lane_dir = state / settings.lane
    lane_dir.mkdir(mode=0o755, exist_ok=True)
    lane_dir.chmod(0o755)
    secrets_env = read_env(state / "compose.env")
    if settings.lane == "empty":
        password = empty_database(state, settings, secrets_env)
    else:
        password = secrets_env[f"ONTOLOGY_{settings.lane.upper()}_DB_PASSWORD"]
    dsn = make_conninfo(host="postgres", dbname=settings.database, user=settings.database, password=password)
    with psycopg.connect(dsn, connect_timeout=8) as conn:
        for filename in ("schema.sql", "test_env_state.sql"):
            conn.execute((SOURCE / filename).read_text(encoding="utf-8"))
        outcome = sync_identities(conn, settings)
    print(f"{outcome.summary}，新增 {outcome.added}，更新 {outcome.updated}", flush=True)
    onboarding = tuple(CompanyConfig(f"{settings.lane}-{item['company_suffix']}", item["name"], kind,
                                     f"{settings.lane}-{item['company_suffix']}", ())
                       for kind, item in MANIFEST["onboarding"].items()) if targets else ()
    provision = replace(settings, companies=(*settings.companies, *onboarding))
    companies = [company.id for company in provision.companies]
    graph = [company.id for key, company in targets.items() if MANIFEST["cases"][key].get("graph")]
    runtime = {
        "DATABASE_URL": dsn,
        "ONTOLOGY_TEST_DATABASE": settings.database, "ONTOLOGY_TEST_DB_USER": settings.database,
        "DOCUMENT_JOBS_COMPANIES": " ".join(companies),
        "DOCUMENT_SEARCH_COMPANIES": " ".join(companies),
        "GRAPH_ENABLED_COMPANIES": " ".join(graph), "GRAPH_FIXTURE_COMPANIES": " ".join(graph),
    }
    for company in provision.companies:
        if settings.lane == "empty":
            claim_workspace(state, settings, company)
        binding = ensure_workspace(provision, company)
        binding_probe(binding)
        runtime.update(binding.runtime_env())
    write_env(state / f"{settings.lane}.env", runtime)
    atomic_write(lane_dir / "mode", "fixed\n")


class CompanyClients:
    def __init__(self, clients):
        self.clients = clients

    def for_company(self, fixture_id):
        return self.clients[fixture_id]


def login(stack, settings, admin, company_id=None):
    http = stack.enter_context(httpx.Client(base_url=f"http://{settings.lane}-api:18090", trust_env=False,
                                           headers={"Host": urlsplit(settings.origin).hostname}, timeout=130))
    response = http.post("/api/login", json={"username": admin.username, "password": admin.password})
    if response.status_code != 200 or response.json()["user"]["companyId"] != company_id:
        raise FixtureBlocked(f"{settings.lane} 样例账号登录或公司归属验证失败")
    stack.callback(http.post, "/api/logout")
    return http


def write_ready(state, settings):
    target = {"lane": settings.lane, "database_id": settings.database,
              "workspace_ids": sorted(company.workspace for company in settings.companies)}
    atomic_write(state / settings.lane / "ready.json", json.dumps(target) + "\n", 0o644)


def verify_https(settings):
    expected = {"lane": settings.lane, "ready": True, "database_id": settings.database,
                "workspace_ids": sorted(company.workspace for company in settings.companies)}
    certificate = ssl.create_default_context(cafile="/run/ontology-ca/ca.pem")
    response = httpx.get(settings.origin + "/api/test-ready", verify=certificate, timeout=10, trust_env=False)
    if response.status_code != 200 or response.json() != expected:
        raise FixtureBlocked(f"{settings.lane} 的 HTTPS 就绪目标不匹配")


def verify_model(state, settings, credentials):
    company = settings.companies[0]
    writer = _Gateway(GATEWAY_URL, _read_token(state / f"writer-{company.workspace}.token"), company.workspace)
    flow, expected = (LIVE_FLOW, credentials.model) if credentials else (PILOT_FLOW, "ontology-fixed")
    response = writer.post(f"flow/{flow}/service/text-completion", "list-models")
    if not any(model.get("id") == expected for model in response.get("models") or ()):
        raise FixtureBlocked(f"{settings.lane} 的生成处理器未读回预期模型")


def seed(state, settings):
    with ExitStack() as stack:
        login(stack, settings, settings.platform_admin)
        if settings.lane != "empty":
            clients = {key: (company.id, login(stack, settings, company.admins[0], company.id))
                       for key, company in fixed_targets(settings).items()}
            fixture_state = ensure_fixtures(CompanyClients(clients), FIXTURE_IDS)
            atomic_write(state / settings.lane / "fixtures.json",
                         json.dumps(asdict(fixture_state), ensure_ascii=False) + "\n")
        else:
            for company in settings.companies:
                login(stack, settings, company.admins[0], company.id)


def config_stamp(settings, credentials):
    captured = {"settings": asdict(settings), "live": asdict(credentials) if credentials else None}
    return sha256(json.dumps(captured, sort_keys=True).encode()).hexdigest() + "\n"


def ensure_live_flow(state, settings, company, credentials):
    lane = settings.lane
    admin = _Gateway(GATEWAY_URL, _read_token(state / "trustgraph-admin-token"), company.workspace)
    definition = _blueprints()[PILOT_FLOW]
    definition["description"] = "隔离本地验收真实生成模型"
    definition["flow"][f"text-completion-live-{lane}:{{id}}"] = definition["flow"].pop("text-completion:{id}")
    keys = {"blueprint-name": LIVE_FLOW}
    if LIVE_FLOW not in (admin.post("flow", "list-blueprints").get("blueprint-names") or ()):
        admin.post("flow", "put-blueprint", **keys, **{"blueprint-definition": json.dumps(definition, ensure_ascii=False)})
    else:
        saved = admin.post("flow", "get-blueprint", **keys)["blueprint-definition"]
        if json.loads(saved) != definition:
            raise FixtureBlocked("真实 Flow 蓝图与当前环境不匹配")
    keys["flow-id"] = LIVE_FLOW
    expected = {"llm-model": credentials.model, "embeddings-model": "ontology-fixed"}
    if LIVE_FLOW not in (admin.post("flow", "list-flows").get("flow-ids") or ()):
        admin.post("flow", "start-flow", **keys, description=definition["description"], parameters=expected)
    flow = json.loads(admin.post("flow", "get-flow", **{"flow-id": LIVE_FLOW})["flow"])
    if flow.get("blueprint-name") != LIVE_FLOW or any(flow["parameters"].get(k) != v for k, v in expected.items()):
        raise FixtureBlocked("真实 Flow 的独立生成模型或固定嵌入不匹配")


def check_queued(conn):
    states = [row[0] for row in conn.execute("""
            SELECT status FROM document_jobs WHERE status IN ('queued', 'running')
            UNION SELECT result->>'extractionStatus' FROM document_jobs
              WHERE result->>'extractionStatus' IN ('queued', 'running')
            UNION SELECT status FROM document_search_state WHERE status='indexing'
            UNION SELECT 'queued' FROM graph_index_queue
            UNION SELECT status FROM graph_index_runs WHERE status='building'
    """).fetchall()]
    require_live_mode(scoped_configured=True, job_states=states)


def queue_idle(runtime):
    with psycopg.connect(runtime["DATABASE_URL"], connect_timeout=5) as conn:
        check_queued(conn)


def switch_live(state, settings, credentials):
    runtime_path = state / f"{settings.lane}.env"
    runtime = read_env(runtime_path)
    queue_idle(runtime)
    for company in fixed_targets(settings).values():
        ensure_live_flow(state, settings, company, credentials)
        prefix = "TRUSTGRAPH_" if company.id == "buyer" else "TRUSTGRAPH_" + company.id.replace("-", "_").upper() + "_"
        runtime[prefix + "FLOW"] = LIVE_FLOW
    write_env(state / f"live-{settings.lane}.env",
              {"OPENAI_BASE_URL": credentials.base_url, "OPENAI_TOKEN": credentials.api_key,
               "ONTOLOGY_LIVE_MODEL": credentials.model})
    write_env(runtime_path, runtime)
    atomic_write(state / settings.lane / "mode", "live\n")


def cleanup_scope(state, settings, run_id):
    directory = state / "empty"
    if settings.lane != "empty" or not run_id or not (directory / "run-id").is_file():
        raise FixtureBlocked("清理需要当前轮次的空环境归属记录")
    if (directory / "run-id").read_text(encoding="utf-8").strip() != run_id:
        raise FixtureBlocked("空环境归属与清理轮次不匹配")
    record = allocation(state, settings, create=True)
    runtime_path = state / "empty.env"
    needs_postgres = record["role_intent"] or record["database_intent"]
    if runtime_path.exists():
        if not needs_postgres:
            raise FixtureBlocked("空环境运行配置缺少数据库分配归属")
        runtime = read_env(runtime_path)
        target = conninfo_to_dict(runtime["DATABASE_URL"])
        if (target.get("host") != "postgres" or target.get("dbname") != settings.database
                or target.get("user") != settings.database
                or runtime["ONTOLOGY_TEST_DATABASE"] != settings.database
                or runtime["ONTOLOGY_TEST_DB_USER"] != settings.database):
            raise FixtureBlocked("空环境运行配置与清理归属不匹配")
    secrets_env = read_env(state / "compose.env") if needs_postgres else None
    database = False
    if needs_postgres:
        with postgres_admin(secrets_env) as conn:
            _, database = empty_pg_scope(conn, settings, record)
    if database:
        password = _private_text(directory / "database-password", "空环境数据库密码", {0o600}).strip()
        with psycopg.connect(host="postgres", dbname=settings.database, user=settings.database,
                             password=password, connect_timeout=5) as conn:
            if conn.execute("SELECT current_database(), current_user").fetchone() != (settings.database,) * 2:
                raise FixtureBlocked("空环境数据库实际连接与清理归属不匹配")
            initialized = conn.execute("SELECT to_regclass('test_env_identity_lane')").fetchone()[0] is not None
            if initialized:
                if (conn.execute("SELECT lane, origin FROM test_env_identity_lane").fetchone()
                        != ("empty", settings.origin)
                        or dict(conn.execute("SELECT company_id, workspace FROM test_env_company_identity").fetchall())
                        != record["workspace_plan"]):
                    raise FixtureBlocked("空环境数据库应用归属与清理轮次不匹配")
                check_queued(conn)
            elif runtime_path.exists():
                raise FixtureBlocked("已启用空环境缺少完整应用归属")
    if not record["workspace_claims"]:
        return record, secrets_env, None, [], sorted(record["workspace_plan"].values())
    token = _read_token(state / "trustgraph-admin-token")
    system = _Gateway(GATEWAY_URL, token)
    known = {item["id"]: item for item in system.post("iam", "list-workspaces").get("workspaces") or []}
    owned = []
    absent = []
    for company in settings.companies:
        reference = {"workspace_record": {"id": company.workspace}}
        workspace = known.get(company.workspace)
        if workspace is None:
            absent.append(company.workspace)
            continue
        if (company.workspace not in record["workspace_claims"]
                or workspace["name"] != f"ontology-test:{settings.database}:{company.id}"):
            raise FixtureBlocked("TrustGraph Workspace 与清理归属不匹配")
        scoped = _Gateway(GATEWAY_URL, token, company.workspace)
        if not workspace["enabled"]:
            owned.append((company, reference, scoped, (), (), False))
            continue
        users = scoped.post("iam", "list-users").get("users") or []
        if len(users) > 1 or (users and (users[0]["username"] != _writer_name(company.workspace)
                                       or users[0]["roles"] != ["writer"])):
            raise FixtureBlocked("空 Workspace 中存在未知 IAM 用户")
        keys = (scoped.post("iam", "list-api-keys", user_id=users[0]["id"]).get("api_keys") or []) if users else []
        if any(key["name"] != "ontology-test" for key in keys):
            raise FixtureBlocked("空 Workspace 中存在未知 IAM 密钥")
        flows = scoped.post("flow", "list-flows").get("flow-ids") or []
        collections = [record["collection"] for record in
                       (scoped.post("collection-management", "list-collections").get("collections") or [])]
        if not set(flows) <= _blueprints().keys() or not set(collections) <= set(COLLECTIONS):
            raise FixtureBlocked("空 Workspace 中存在未知 Flow 或集合")
        owned.append((company, reference, scoped, flows, collections, True))
    return record, secrets_env, system, owned, sorted(absent)


def cleanup_empty(state, settings, run_id):
    record, secrets_env, system, workspaces, absent = cleanup_scope(state, settings, run_id)
    record["cleaning"] = True
    save_allocation(state, record)
    for company, reference, scoped, flows, collections, enabled in workspaces:
        progress = record["workspaces"].setdefault(company.workspace, {
            "workspaceId": company.workspace, "collection_targets": [], "collections_removed": [],
            "workspace_disabled": False, "physical_purge_verified": False,
        })
        if enabled:
            progress["collection_targets"] = sorted(set(progress["collection_targets"]) | set(collections))
            save_allocation(state, record)
            for collection in collections:
                scoped.post("collection-management", "delete-collection", collection=collection)
            for flow in flows:
                scoped.post("flow", "stop-flow", **{"flow-id": flow})
            if (scoped.post("collection-management", "list-collections").get("collections")
                    or scoped.post("flow", "list-flows").get("flow-ids")):
                raise FixtureBlocked("空 Workspace 的 Flow 或集合仍在活动")
            progress["collections_removed"] = progress["collection_targets"]
            save_allocation(state, record)
            system.post("iam", "disable-workspace", **reference)
        if system.post("iam", "get-workspace", **reference)["workspace"]["enabled"]:
            raise FixtureBlocked("空 Workspace 未停用")
        token = state / f"writer-{company.workspace}.token"
        token.unlink(missing_ok=True)
        progress["workspace_disabled"] = True
        save_allocation(state, record)
    if secrets_env is not None:
        name = sql.Identifier(settings.database)
        with postgres_admin(secrets_env) as conn:
            role, database = empty_pg_scope(conn, settings, record)
            if database:
                conn.execute(sql.SQL("DROP DATABASE {}").format(name))
            record["database_dropped"] = True
            save_allocation(state, record)
            if role:
                conn.execute(sql.SQL("DROP ROLE {}").format(name))
            record["role_dropped"] = True
            save_allocation(state, record)
    results = [{key: row[key] for key in ("workspaceId", "collections_removed", "workspace_disabled",
                                          "physical_purge_verified")}
               for ident, row in record["workspaces"].items() if ident not in absent]
    if any(not row["workspace_disabled"] for row in results):
        raise FixtureBlocked("空 Workspace 清理未完成")
    atomic_write(state / f"empty-cleanup-{run_id}.json",
                 json.dumps({"run_id": run_id, "database_id": settings.database, "database_dropped": True,
                             "role_dropped": True, "workspaces": results,
                             "verified_absent_workspaces": absent}) + "\n")
    cleanup_files(state)


def cleanup_files(state):
    directory = state / "empty"
    for path in (state / "empty.env", directory / "database-password", directory / "ready.json",
                 directory / "platform-password", directory / "buyer-password", directory / "supplier-password",
                 directory / "mode", directory / "config-stamp", directory / "paused-ready.json",
                 directory / "allocation.json", directory / "run-id"):
        path.unlink(missing_ok=True)


def cli():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["preflight", "prepare", "seed", "check-idle", "switch-live", "ready",
                                           "verify", "verify-model", "unchanged", "record-config",
                                           "check-cleanup", "cleanup"])
    parser.add_argument("lane", choices=ORIGINS)
    parser.add_argument("--mode", choices=["fixed", "live"], default="fixed")
    parser.add_argument("--run-id")
    args = parser.parse_args()
    try:
        state = Path(os.environ["ONTOLOGY_TEST_STATE_DIR"])
        if args.lane == "empty":
            cleanup = args.action in ("cleanup", "check-cleanup")
            if cleanup and args.run_id and re.fullmatch(r"[a-z0-9][a-z0-9_]{0,31}", args.run_id):
                transcript = state / f"empty-cleanup-{args.run_id}.json"
                if transcript.is_file():
                    pointer = state / "empty" / "run-id"
                    if pointer.exists() and pointer.read_text(encoding="utf-8").strip() != args.run_id:
                        raise FixtureBlocked("空环境清理记录不属于当前挂载")
                    result = json.loads(_private_text(transcript, "空环境完成记录", {0o600}))
                    if (result["run_id"], result["database_id"], result["database_dropped"], result["role_dropped"]) != (
                        args.run_id, "ontology_empty_" + args.run_id, True, True,
                    ):
                        raise FixtureBlocked("空环境清理记录不完整")
                    if args.action == "cleanup" and pointer.exists():
                        cleanup_files(state)
                    return
            settings = empty_settings(state, args.run_id, create=args.action == "preflight", cleanup=cleanup)
        else:
            if args.action == "preflight":
                install_example(state)
            settings = getattr(load_config(state / "test-config.toml"), args.lane)
        if args.mode == "live" or args.action == "switch-live":
            credentials = live_credentials(state, args.lane)
        else:
            credentials = None
        if args.action == "prepare":
            setup_fixed(state, settings)
        elif args.action == "seed":
            seed(state, settings)
        elif args.action == "check-idle":
            queue_idle(read_env(state / f"{args.lane}.env"))
        elif args.action == "switch-live":
            switch_live(state, settings, credentials)
        elif args.action == "ready":
            write_ready(state, settings)
        elif args.action == "verify":
            verify_https(settings)
        elif args.action == "verify-model":
            verify_model(state, settings, credentials)
        elif args.action in ("unchanged", "record-config"):
            stamp = state / settings.lane / "config-stamp"
            expected = config_stamp(settings, credentials)
            if args.action == "record-config":
                atomic_write(stamp, expected)
            elif not stamp.is_file() or stamp.read_text(encoding="utf-8") != expected:
                raise SystemExit(1)
        elif args.action == "check-cleanup":
            cleanup_scope(state, settings, args.run_id)
        elif args.action == "cleanup":
            cleanup_empty(state, settings, args.run_id)
        elif args.lane != "empty":
            fixed_targets(settings)
    except (ValueError, FixtureBlocked) as error:
        print(f"环境阻塞：{error}", flush=True)
        raise SystemExit(2) from None
    except (OSError, psycopg.Error, httpx.HTTPError, KeyError) as error:
        print(f"环境阻塞：{type(error).__name__}", flush=True)
        raise SystemExit(2) from None


if __name__ == "__main__":
    cli()
