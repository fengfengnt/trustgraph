from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
from pathlib import Path
import re
import ssl
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    import httpx


ORIGINS = {
    "auto": "https://ontology-auto.lvh.me",
    "empty": "https://ontology-empty.lvh.me",
}
COMPANY_ROLES = {"buyer": "采购商", "supplier": "供应商"}
GRAPH_ORIGIN = "https://trustgraph.lvh.me"


class EnvironmentBlocked(RuntimeError):
    pass


class TargetUnavailable(EnvironmentBlocked):
    pass


@dataclass(frozen=True)
class Target:
    lane: str
    database_id: str
    workspace_ids: tuple[str, ...]

    @property
    def origin(self):
        return ORIGINS[self.lane]

    def validate(self, scope):
        lane = "auto" if scope == "fixed" else "empty"
        database = r"ontology_auto" if lane == "auto" else r"ontology_empty_[a-z0-9][a-z0-9_]{0,47}"
        if (self.lane != lane or not re.fullmatch(database, self.database_id)
                or not self.workspace_ids
                or any(not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", value)
                       for value in self.workspace_ids)
                or tuple(sorted(set(self.workspace_ids))) != self.workspace_ids):
            raise EnvironmentBlocked("invalid expected target")


@dataclass(frozen=True)
class Credential:
    username: str
    password: str = field(repr=False)
    company_id: str | None = None


class TargetRuntime:
    def __init__(self, *, fixed, provision=None, release=None, credentials=None, maintenance=None,
                 ca_file=None, transport=None):
        self.fixed = fixed
        self.provision = provision
        self.release = release
        self._credentials = credentials or {}
        self._maintenance = maintenance or {}
        self._tls = ssl.create_default_context(cafile=ca_file)
        self._transport = transport

    def client(self, target):
        return self._http_client(target.origin)

    def _http_client(self, origin):
        import httpx

        def bound_origin(request):
            if request.url.copy_with(path="", query=None, fragment=None) != httpx.URL(origin):
                raise ValueError("request is outside the verified origin")

        return httpx.Client(base_url=origin, verify=self._tls, trust_env=False,
                            transport=self._transport, event_hooks={"request": [bound_origin]})

    def verify(self, target):
        import httpx

        try:
            with self.client(target) as client:
                response = client.get("/api/test-ready")
                media_type = response.headers.get("content-type", "").partition(";")[0].lower()
                if response.status_code in {502, 504} or (response.status_code == 503 and media_type == "text/html"):
                    raise TargetUnavailable("HTTPS test upstream unavailable")
                response.raise_for_status()
                actual = response.json()
        except httpx.ConnectError as exc:
            if isinstance(exc.__cause__, BaseException) and "CERTIFICATE_VERIFY_FAILED" in str(exc):
                raise EnvironmentBlocked("HTTPS certificate or hostname verification failed") from exc
            raise TargetUnavailable("HTTPS test upstream unavailable") from exc
        except (httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            raise TargetUnavailable("HTTPS test upstream unavailable") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise EnvironmentBlocked("scoped HTTPS readiness unavailable") from exc
        if (not isinstance(actual, dict) or actual.get("ready") is not True
                or actual.get("lane") != target.lane or actual.get("database_id") != target.database_id
                or actual.get("workspace_ids") != list(target.workspace_ids)):
            raise EnvironmentBlocked("target identity mismatch")

    def credential(self, target, role, identity):
        try:
            return self._credentials[target.lane][role][identity]
        except KeyError as exc:
            raise EnvironmentBlocked("expected test identity unavailable") from exc

    @contextmanager
    def database(self, target):
        import psycopg
        from psycopg.conninfo import conninfo_to_dict
        from psycopg.rows import dict_row

        self.verify(target)
        try:
            dsn = self._maintenance[target.lane]["database"]
            parameters = conninfo_to_dict(dsn)
            if set(parameters) != {"host", "dbname", "user", "password"} or (
                (parameters["host"], parameters["dbname"], parameters["user"])
                != ("postgres", target.database_id, target.database_id)
            ):
                raise EnvironmentBlocked("maintenance DSN differs from the expected database scope")
            conn = psycopg.connect(dsn, row_factory=dict_row, connect_timeout=5)
        except (KeyError, psycopg.Error) as exc:
            raise EnvironmentBlocked("scoped test database unavailable") from exc
        with conn:
            identity = conn.execute("SELECT current_database() AS database_id, current_user AS database_user").fetchone()
            owner = conn.execute("SELECT lane, origin FROM test_env_identity_lane").fetchone()
            if (identity != {"database_id": target.database_id, "database_user": target.database_id}
                    or owner != {"lane": target.lane, "origin": target.origin}):
                raise EnvironmentBlocked("scoped database identity mismatch")
            yield conn

    def graph(self, target, company_id, clients):
        self.verify(target)
        try:
            binding = self._maintenance[target.lane]["graph"][company_id]
        except KeyError as exc:
            raise EnvironmentBlocked("scoped TrustGraph company unavailable") from exc
        return WorkspaceProbe(clients.enter_context(self._http_client(GRAPH_ORIGIN)), **binding)


class WorkspaceProbe:
    collection = "approved"

    def __init__(self, client, *, workspace, token, mutable=False):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", workspace) or not re.fullmatch(r"tg_[A-Za-z0-9_-]+", token):
            raise EnvironmentBlocked("invalid private Workspace binding")
        self._client = client
        self._workspace = workspace
        self._token = token
        self._mutable = mutable
        expected = {"username": f"ontology-test-writer-{workspace}", "default_workspace": workspace,
                    "enabled": True, "roles": ["writer"]}
        user = self._post("iam", operation="whoami").get("user") or {}
        if any(user.get(key) != value for key, value in expected.items()):
            raise EnvironmentBlocked("Workspace writer identity mismatch")

    def _post(self, resource, *, missing_document=False, **body):
        import httpx

        try:
            response = self._client.post(f"/api/v1/{resource}", json={**body, "workspace": self._workspace},
                                         headers={"Authorization": f"Bearer {self._token}"}, timeout=12)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise EnvironmentBlocked("scoped TrustGraph request failed") from exc
        error = data.get("error") if isinstance(data, dict) else None
        if missing_document and isinstance(error, dict) and error.get("message") in {
            "No such document row?", f"Document not found: {body['document-id']}",
        }:
            return None
        if not isinstance(data, dict) or error:
            raise EnvironmentBlocked("scoped TrustGraph returned an error")
        return data

    def list_collections(self) -> list[dict]:
        values = self._post("collection-management", operation="list-collections").get("collections")
        return values or []

    def request(self, service, body):
        if service != "sparql" or body.get("collection") != self.collection:
            raise ValueError("only approved collection readback is supported")
        if not body["query"].lstrip().startswith("SELECT "):
            raise ValueError("only SELECT is supported by the Workspace probe")
        return self._post("flow/pilot/service/sparql", **body)

    def read_facts(self, ids):
        from backend.trustgraph_client import TrustGraph

        return TrustGraph.read_facts(self, {str(UUID(str(identifier))) for identifier in ids})

    def collection_empty(self, collection) -> bool:
        result = self.request("sparql", {"query": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1",
                                         "collection": collection, "limit": 1})
        bindings = result.get("bindings")
        if not isinstance(bindings, list):
            raise EnvironmentBlocked("collection query did not return bindings")
        return not bindings

    def delete_collection(self, collection):
        if not self._mutable or collection != self.collection or not self.collection_empty(collection):
            raise EnvironmentBlocked("collection is outside the empty onboarding scope")
        self._post("collection-management", operation="delete-collection", collection=collection)

    def restore_collection(self, metadata):
        if not self._mutable or metadata.get("collection") != self.collection:
            raise EnvironmentBlocked("collection is outside the onboarding scope")
        self._post("collection-management", operation="update-collection", collection=self.collection,
                   name=metadata["name"], description=metadata.get("description", ""), tags=metadata.get("tags", []))

    def remove_job_documents(self, job_id, attempt):
        if type(attempt) is not int or attempt < 1:
            raise ValueError("invalid document job attempt")
        source = f"urn:doc:yunhe:p01:{UUID(str(job_id))}:{attempt}"
        active = self._post("librarian", operation="list-processing").get("processing-metadatas")
        if not isinstance(active, list) or any(row.get("id") == source for row in active):
            raise EnvironmentBlocked("document job processing has not been confirmed inactive")
        for document in (f"{source}:result", source):
            reference = {"document-id": document}
            if self._post("librarian", operation="get-document-metadata", missing_document=True, **reference) is None:
                continue
            self._post("librarian", operation="remove-document", **reference)
            if self._post("librarian", operation="get-document-metadata", missing_document=True, **reference) is not None:
                raise EnvironmentBlocked("document job artifact is still present")


@dataclass(frozen=True)
class CaseContext:
    run_id: str
    case_id: str
    mode: str
    role: str | None
    target: Target
    client: httpx.Client = field(repr=False)
    report_dir: Path
    _runtime: TargetRuntime = field(repr=False)
    _supporting_roles: tuple[str, ...] = field(repr=False)
    _clients: ExitStack = field(repr=False)
    _cleanup: list[tuple[str, Callable]] = field(default_factory=list, init=False, repr=False)
    _wait: list[tuple[str, Callable]] = field(default_factory=list, init=False, repr=False)

    @property
    def base_url(self):
        return self.target.origin

    def credentials(self, role=None, *, identity="default") -> Credential:
        role = self.role if role is None else role
        if not role or (role != self.role and role not in self._supporting_roles):
            raise ValueError(f"role {role!r} is outside the selected case")
        return self._runtime.credential(self.target, role, identity)

    def session(self, role=None, *, identity="default") -> httpx.Client:
        import httpx

        role = self.role if role is None else role
        credential = self.credentials(role, identity=identity)
        client = self._clients.enter_context(self._runtime.client(self.target))

        def logout():
            if client.cookies:
                client.post("/api/logout").raise_for_status()

        self.defer_cleanup("application session", logout)
        try:
            response = client.post("/api/login", json={"username": credential.username, "password": credential.password})
            response.raise_for_status()
            data = response.json()
            user = data["user"]
            companies = data["companies"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise EnvironmentBlocked("test account authentication failed") from exc
        expected_role = "platform_admin" if role == "platform" else "company_admin"
        if (not isinstance(user, dict) or user.get("username") != credential.username.lower()
                or user.get("role") != expected_role
                or user.get("companyId") != credential.company_id or not client.cookies):
            raise EnvironmentBlocked("test account identity mismatch")
        if role in COMPANY_ROLES and (not isinstance(companies, list) or not any(
            isinstance(company, dict) and company.get("id") == credential.company_id
            and company.get("role") == COMPANY_ROLES[role] for company in companies
        )):
            raise EnvironmentBlocked("test company role mismatch")
        return client

    def defer_cleanup(self, label: str, callback: Callable[[], None]) -> None:
        self._cleanup.append((label, callback))

    def defer_wait(self, label: str, callback: Callable[[], None]) -> None:
        self._wait.append((label, callback))

    def database(self):
        return self._runtime.database(self.target)

    def graph(self, company_id):
        return self._runtime.graph(self.target, company_id, self._clients)


def smoke(ctx: CaseContext) -> None:
    # The runner verifies the full target before invoking any case.
    pass
