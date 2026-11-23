"""Prepare and check isolated TrustGraph Workspaces on the local WSL network."""
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import secrets
import tempfile

import httpx
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from test_env_config import CompanyConfig, ConfigError, LaneConfig, WORKSPACE_ID_PATTERN, _private_text


PILOT_FLOW = "pilot"
APPROVED_COLLECTION = "approved"
PARSE_FLOW = "ontology-docling-parse"
STAGING_COLLECTION = "ontology-docling-staging"
DOCUMENT_FLOW = "ontology-document-index"
SEARCH_COLLECTION = "ontology-document-search"
COLLECTIONS = (APPROVED_COLLECTION, STAGING_COLLECTION, SEARCH_COLLECTION)
GATEWAY_URL = "http://tg-gateway:8088"
_SOURCE = Path(__file__).resolve().parent


class WorkspaceError(ValueError):
    pass


def _read_token(path):
    try:
        token = _private_text(path, "TrustGraph 凭据", {0o400, 0o600}).strip()
    except ConfigError as error:
        raise WorkspaceError(str(error)) from None
    if not re.fullmatch(r"tg_[A-Za-z0-9_-]+", token):
        raise WorkspaceError("TrustGraph 凭据格式无效")
    return token


@dataclass(frozen=True)
class WorkspaceBinding:
    company_id: str
    workspace_id: str
    token_file: Path
    gateway_url: str = field(default=GATEWAY_URL, init=False)

    def runtime_env(self) -> dict[str, str]:
        prefix = "TRUSTGRAPH_"
        if self.company_id != "buyer":
            prefix += self.company_id.replace("-", "_").upper() + "_"
        return {
            "TRUSTGRAPH_URL": self.gateway_url,
            prefix + "WORKSPACE": self.workspace_id,
            prefix + "TOKEN": _read_token(self.token_file),
            prefix + "FLOW": PILOT_FLOW,
            prefix + "COLLECTION": APPROVED_COLLECTION,
        }


@dataclass(frozen=True)
class ProbeResult:
    failures: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.failures


class _Gateway:
    def __init__(self, url, token, workspace=None):
        self.url = url
        self.headers = {"Authorization": f"Bearer {token}"}
        self.workspace = workspace

    def post(self, resource, operation=None, **body):
        if self.workspace is not None:
            body.setdefault("workspace", self.workspace)
        if operation is not None:
            body["operation"] = operation
        label = resource + (f"/{operation}" if operation is not None else "")
        # The workspace can be registered before Flow subscribes to its request queue.
        attempts = 3 if label == "flow/list-blueprints" else 1
        for attempt in range(attempts):
            try:
                response = httpx.post(
                    f"{self.url}/api/v1/{resource}", json=body, headers=self.headers,
                    timeout=12, trust_env=False,
                )
                response.raise_for_status()
                result = response.json()
                break
            except httpx.ReadTimeout:
                if attempt == attempts - 1:
                    raise WorkspaceError(f"TrustGraph {label} 超时") from None
            except (httpx.HTTPError, ValueError):
                raise WorkspaceError(f"TrustGraph {label} 不可用") from None
        if not isinstance(result, dict) or result.get("error"):
            error = result.get("error") if isinstance(result, dict) else None
            kind = error.get("type") if isinstance(error, dict) else None
            suffix = f" ({kind})" if isinstance(kind, str) and re.fullmatch(r"[a-z-]{1,40}", kind) else ""
            raise WorkspaceError(f"TrustGraph {label} 返回错误{suffix}")
        return result


def _writer_name(workspace):
    return f"ontology-test-writer-{workspace}"


def _check_writer(user, workspace):
    if (user.get("default_workspace") != workspace or user.get("username") != _writer_name(workspace)
            or user.get("roles") != ["writer"] or user.get("enabled") is not True):
        raise WorkspaceError("TrustGraph IAM 凭据的 Workspace 或 writer 角色不匹配")


def _save_token(path, token):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        file.write(token + "\n")
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


@contextmanager
def _provision_lock(state):
    with (state / "provision.lock").open("a", encoding="utf-8") as lock:
        if os.name == "posix":
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _blueprints():
    # The bootstrap runner mounts this directory for the seed and existing Flow inputs.
    root = Path(os.environ.get("ONTOLOGY_TEST_TG_BLUEPRINT_DIR", _SOURCE.parent / "deploy/ontology-wsl/trustgraph"))
    try:
        pilot = json.loads((root / "bootstrap.json").read_text(encoding="utf-8"))["flow-blueprint"][PILOT_FLOW]
        return {
            PILOT_FLOW: pilot,
            PARSE_FLOW: json.loads((_SOURCE / "docling-parse-flow.json").read_text(encoding="utf-8")),
            DOCUMENT_FLOW: json.loads((_SOURCE / "document-index-flow.json").read_text(encoding="utf-8")),
        }
    except (OSError, ValueError, KeyError):
        raise WorkspaceError("无法读取本地 TrustGraph Flow 蓝图") from None


def _fixed_parameters(blueprint):
    return {name: "ontology-fixed" for name in ("llm-model", "embeddings-model")
            if name in blueprint["parameters"]}


def _check_flow(client, name, blueprint):
    response = client.post("flow", "get-flow", **{"flow-id": name})
    flow = json.loads(response["flow"])
    expected = {
        interface: {direction: topic.format(workspace=client.workspace, id=name)
                    for direction, topic in endpoints.items()}
        for interface, endpoints in blueprint["interfaces"].items()
    }
    interfaces = flow.get("interfaces") or {}
    if flow.get("blueprint-name") != name or any(interfaces.get(key) != value for key, value in expected.items()):
        raise WorkspaceError(f"TrustGraph Flow {name} 接口或队列归属不匹配")
    parameters = flow.get("parameters") or {}
    for parameter, value in _fixed_parameters(blueprint).items():
        if parameters.get(parameter) != value:
            raise WorkspaceError(f"TrustGraph Flow {name} 的模型参数 {parameter} 不符合固定模式")


def _provision_flows(admin):
    known_blueprints = set(admin.post("flow", "list-blueprints").get("blueprint-names") or ())
    known_flows = set(admin.post("flow", "list-flows").get("flow-ids") or ())
    for name, definition in _blueprints().items():
        if name not in known_blueprints:
            admin.post("flow", "put-blueprint", **{
                "blueprint-name": name, "blueprint-definition": json.dumps(definition, ensure_ascii=False),
            })
        else:
            existing = admin.post("flow", "get-blueprint", **{"blueprint-name": name})
            if json.loads(existing["blueprint-definition"]) != definition:
                raise WorkspaceError(f"TrustGraph Flow 蓝图 {name} 与本地配置不一致")
        if name in known_flows:
            _check_flow(admin, name, definition)
        else:
            admin.post("flow", "start-flow", description=definition["description"], parameters=_fixed_parameters(definition), **{
                "flow-id": name, "blueprint-name": name,
            })


def _provision_writer(admin, binding):
    workspace = binding.workspace_id
    username = _writer_name(workspace)
    writer = next((user for user in (admin.post("iam", "list-users").get("users") or ())
                   if user["username"] == username), None)
    if writer is None:
        writer = admin.post("iam", "create-user", user={
            "username": username, "enabled": True, "roles": ["writer"], "password": secrets.token_urlsafe(32),
        })["user"]
    _check_writer(writer, workspace)
    if not binding.token_file.exists():
        # An interrupted mint may have left a key whose plaintext was never saved.
        keys = admin.post("iam", "list-api-keys", user_id=writer["id"]).get("api_keys") or ()
        for key in keys:
            if key["name"] == "ontology-test":
                admin.post("iam", "revoke-api-key", key_id=key["id"])
        minted = admin.post("iam", "create-api-key", key={"user_id": writer["id"], "name": "ontology-test"})
        _save_token(binding.token_file, minted["api_key_plaintext"])
    scoped = _Gateway(binding.gateway_url, _read_token(binding.token_file), workspace)
    _check_writer(scoped.post("iam", "whoami").get("user") or {}, workspace)


def ensure_workspace(settings: LaneConfig, company: CompanyConfig) -> WorkspaceBinding:
    """Create local resources once and reject bindings owned by a different company."""
    if company not in settings.companies or not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", company.id):
        raise WorkspaceError("TrustGraph Workspace 的企业归属无效")
    if not re.fullmatch(WORKSPACE_ID_PATTERN, company.workspace):
        raise WorkspaceError("TrustGraph Workspace 必须以小写字母开头，只能使用小写字母、数字和连字符，最多 48 个字符")
    state_path = os.environ.get("ONTOLOGY_TEST_STATE_DIR")
    if not state_path or not Path(state_path).is_dir():
        raise WorkspaceError("找不到 ONTOLOGY_TEST_STATE_DIR 本地私有运行目录")
    state = Path(state_path)
    workspace = company.workspace
    owner = f"ontology-test:{settings.database}:{company.id}"
    binding = WorkspaceBinding(company.id, workspace, state / f"writer-{workspace}.token")
    with _provision_lock(state):
        admin_token = _read_token(state / "trustgraph-admin-token")
        system = _Gateway(binding.gateway_url, admin_token)
        record = next((item for item in (system.post("iam", "list-workspaces").get("workspaces") or ())
                       if item["id"] == workspace), None)
        if record is None:
            record = system.post("iam", "create-workspace", workspace_record={
                "id": workspace, "name": owner, "enabled": True,
            })["workspace"]
        if record.get("name") != owner or record.get("enabled") is not True:
            raise WorkspaceError("TrustGraph Workspace 已有不同归属或已禁用")
        scoped_admin = _Gateway(binding.gateway_url, admin_token, workspace)
        _provision_flows(scoped_admin)
        known = {item["collection"] for item in
                 (scoped_admin.post("collection-management", "list-collections").get("collections") or ())}
        for name in COLLECTIONS:
            if name not in known:
                scoped_admin.post("collection-management", "update-collection", collection=name,
                                  name=name, description="Ontology test", tags=["ontology-test"])
        _provision_writer(scoped_admin, binding)
    return binding


def _probe_flows(client):
    active = set(client.post("flow", "list-flows").get("flow-ids") or ())
    for name, blueprint in _blueprints().items():
        if name not in active:
            raise WorkspaceError(f"缺少 TrustGraph Flow {name}")
        _check_flow(client, name, blueprint)


def probe_workspace(binding: WorkspaceBinding) -> ProbeResult:
    """Check scoped IAM, storage and routed queues without invoking a model."""
    try:
        client = _Gateway(binding.gateway_url, _read_token(binding.token_file), binding.workspace_id)
        _check_writer(client.post("iam", "whoami").get("user") or {}, binding.workspace_id)
    except WorkspaceError as error:
        return ProbeResult((str(error),))

    def collections():
        known = {item["collection"] for item in
                 (client.post("collection-management", "list-collections").get("collections") or ())}
        missing = set(COLLECTIONS) - known
        if missing:
            raise WorkspaceError("缺少 TrustGraph 集合 " + "、".join(sorted(missing)))

    def imports():
        for flow, resource in ((PILOT_FLOW, "triples"), (PILOT_FLOW, "graph-embeddings"),
                               (DOCUMENT_FLOW, "document-embeddings")):
            path = f"/api/v1/flow/{flow}/import/{resource}?workspace={binding.workspace_id}"
            try:
                with connect("ws" + client.url.removeprefix("http") + path, additional_headers=client.headers,
                             proxy=None, open_timeout=6, close_timeout=4):
                    pass
            except (OSError, TimeoutError, WebSocketException):
                raise WorkspaceError(f"TrustGraph {flow}/{resource} WebSocket 写入通道不可用") from None

    # The empty collection produces no vectors, but a request proves Qdrant and RabbitMQ are responding.
    try:
        dimension = int(os.environ.get("ONTOLOGY_TEST_EMBEDDING_DIMENSION", "384"))
        if dimension <= 0:
            raise ValueError
    except ValueError:
        return ProbeResult(("TrustGraph 测试向量维度必须为正整数",))
    vector = [1.0] + [0.0] * (dimension - 1)
    steps = (
        lambda: _probe_flows(client),
        collections,
        lambda: client.post("librarian", "list-documents", **{"include-children": False}),
        imports,
        lambda: client.post(f"flow/{PILOT_FLOW}/service/sparql",
                            query="SELECT ?s WHERE { ?s ?p ?o } LIMIT 1", collection=APPROVED_COLLECTION, limit=1),
        lambda: client.post(f"flow/{PILOT_FLOW}/service/graph-embeddings",
                            collection=APPROVED_COLLECTION, vector=vector, limit=1),
        lambda: client.post(f"flow/{DOCUMENT_FLOW}/service/document-embeddings",
                            collection=SEARCH_COLLECTION, vector=vector, limit=1),
    )
    failures = []
    for check in steps:
        try:
            check()
        except WorkspaceError as error:
            failures.append(str(error))
    return ProbeResult(tuple(failures))
