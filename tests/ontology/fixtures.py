"""Prepare and verify versioned synthetic data through the ontology business API."""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import time
import tomllib
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import httpx


ROOT = Path(__file__).with_name("fixtures")
with (ROOT / "manifest.toml").open("rb") as stream:
    MANIFEST = tomllib.load(stream)
VERSION = MANIFEST["version"]
FIXTURE_IDS = tuple(MANIFEST["cases"])
IN_FLIGHT = frozenset({"queued", "running", "indexing", "building"})


class FixtureBlocked(RuntimeError):
    """A fixture prerequisite could not be prepared or verified."""


@dataclass(frozen=True)
class Evidence:
    fact_id: str
    file: str
    page: int
    excerpt: str


@dataclass(frozen=True)
class CompanyFixture:
    company_id: str
    role: str
    identifier: str
    job_id: str
    document_id: str
    file: str
    sha256: str
    published_fact_ids: tuple[str, ...]
    pending_fact_ids: tuple[str, ...]
    evidence: tuple[Evidence, ...]
    graph_fact_ids: tuple[str, ...]
    graph_entity_id: str | None
    graph_version: str | None
    graph_versions: tuple[str, ...]


@dataclass(frozen=True)
class FixtureState:
    version: int
    companies: dict[str, CompanyFixture]


def require_live_mode(*, scoped_configured: bool, job_states):
    if not scoped_configured:
        raise FixtureBlocked("当前环境缺少专用真实模型配置")
    if IN_FLIGHT.intersection(job_states):
        raise FixtureBlocked("当前环境有在途任务，不能切换模型")


def extraction_fact(role, fact):
    return {
        "subject_type": role["namespace"] + fact["subject_type"],
        "predicate_iri": role["namespace"] + fact["predicate"],
        **{key: fact[key] for key in ("subject", "object", "page", "excerpt")},
    }


def check(condition, message):
    if not condition:
        raise FixtureBlocked(message)


def request(http, method, path, **kwargs):
    try:
        response = http.request(method, path, **kwargs)
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        raise FixtureBlocked(f"{method} {path} 返回 {error.response.status_code}") from None
    except httpx.RequestError:
        raise FixtureBlocked(f"{method} {path} 无法连接或响应超时") from None
    return response


def read(http, path, **kwargs):
    return request(http, "GET", path, **kwargs).json()


def wait_for(fetch, ready, message, *, seconds=240):
    deadline = time.monotonic() + seconds
    while True:
        value = fetch()
        if ready(value):
            return value
        check(time.monotonic() < deadline, message)
        time.sleep(1)


def find_page_item(http, path, predicate, *, envelope=False):
    for offset in range(0, 5000, 50):
        response = read(http, path, params={"offset": offset})
        rows = response["items"] if envelope else response
        item = next((row for row in rows if predicate(row)), None)
        if item is not None or len(rows) < 50:
            return item
    raise FixtureBlocked(f"{path} 无法在限定页数内核对样例")


def ensure_terms(http, prefix, company, existing, role, include_graph):
    wanted = set(role["terms"]) if include_graph else {
        fact[key] for fact in role["facts"] for key in ("subject_type", "predicate")
    }
    by_iri = {term["iri"]: term for term in existing}
    term_ids = {term["id"] for term in existing}
    missing = {}
    for key in sorted(wanted):
        iri = role["namespace"] + key
        term = role["terms"][key]
        if iri in by_iri:
            check(by_iri[iri]["kind"] == term["kind"], f"{company} 样例词条类型冲突")
            continue
        term_id = str(uuid5(NAMESPACE_URL, f"ontology-fixtures:v{VERSION}:{company}:{iri}"))
        check(term_id not in term_ids, f"{company} 的样例词条 IRI 已修改，保留已有词条")
        missing[term_id] = {**term, "iri": iri}
    for term_id, term in missing.items():
        request(http, "PUT", f"{prefix}/terms/{term_id}", json=term)


def ensure_document(http, prefix, file, content):
    path = prefix + "/document-jobs"

    def matching_original(row):
        return (row["filename"] == file
                and request(http, "GET", f"{path}/{row['id']}/source").content == content)

    job = find_page_item(http, path, matching_original)
    if job is None:
        job = request(http, "POST", path, files={"file": (file, content, "application/pdf")}).json()
    job_path = f"{path}/{job['id']}"

    def extraction_finished(detail):
        result = detail.get("result") or {}
        check(detail["status"] != "failed", f"{file} 的 Docling 作业失败")
        if detail["status"] != "succeeded":
            return False
        check(result.get("extractionStatus") in {"queued", "running", "succeeded"},
              f"{file} 的样例抽取未成功")
        return result["extractionStatus"] == "succeeded"

    ready = wait_for(lambda: read(http, job_path), extraction_finished, f"{file} 的抽取等待超时")
    document = ready["documentId"]
    check(request(http, "GET", f"{prefix}/documents/{document}").content == content,
          f"{file} 的正式原件与仓库样例不一致")
    return job["id"], document


def find_fact(rows, document, expected):
    matches = [row for row in rows if row["documentId"] == document
               and all(row[key] == value for key, value in expected.items())]
    check(len(matches) <= 1, "样例证据对应多条重复事实")
    return matches[0] if matches else None


def approve(http, prefix, rows):
    ids = [row["id"] for row in rows if row["publicationStatus"] != "published"]
    if ids:
        result = request(http, "POST", prefix + "/approvals", json={"ids": ids}).json()
        check(result["published"] == len(ids) and result["failed"] == 0, "审批未完成正式事实发布")


def check_formal_readback(http, prefix, role, published):
    params = {"identifierType": role["identifier_type"], "identifier": role["identifier"], "q": role["identifier"]}
    remaining = {row["id"]: row for row in published}
    for _ in range(100):
        result = read(http, prefix + "/facts/search", params=params)
        for item in result["items"]:
            if item["id"] in remaining:
                source = remaining.pop(item["id"])
                check(all(item[key] == source[key] for key in ("documentId", "file", "page", "excerpt")),
                      "正式检索读回的样例来源不一致")
        if not remaining:
            return
        if not result.get("nextCursor"):
            break
        params["cursor"] = result["nextCursor"]
    raise FixtureBlocked("正式检索未从 TrustGraph 读回样例事实")


def ensure_document_search(http, prefix, document, role, graph_was_published):
    path = prefix + "/document-search/catalog"
    entry = lambda: find_page_item(http, path, lambda row: row["id"] == document, envelope=True)
    item = entry()
    check(item is not None, "原文目录缺少样例 PDF")
    if item["status"] == "private":
        check(not graph_was_published, "样例原文当前为私有，保留已有授权状态")
        request(http, "POST", f"{prefix}/documents/{document}/searchability", json={"enabled": True})

    def searchable(row):
        check(row is not None and row["status"] in {"indexing", "searchable"}, "样例原文索引未成功")
        return row["status"] == "searchable"

    wait_for(entry, searchable, "样例原文索引等待超时")
    result = read(http, prefix + "/document-search", params={"q": role["identifier"]})
    check(any(row["documentId"] == document and row["page"] == 1 for row in result["items"]),
          "原文向量检索未读回样例物理第一页")


def ensure_graph(http, prefix, fixture_id, document, role, existing):
    graph = [{
        "documentId": document,
        "recordId": f"edge-{index}",
        "page": edge["page"],
        "excerpt": edge["excerpt"],
        "source": edge["source"],
        "target": edge["target"],
        "classIri": role["namespace"] + edge["class"],
        "predicateIri": role["namespace"] + edge["predicate"],
    } for index, edge in enumerate(role["edges"], 1)]
    batch = str(uuid5(NAMESPACE_URL, f"ontology-fixtures:v{VERSION}:{fixture_id}:graph"))
    graph_rows = [find_fact(existing, document, {
        "subject": edge["source"]["key"], "object": edge["target"]["key"],
        "subject_type": edge["classIri"], "predicate_iri": edge["predicateIri"],
        "page": edge["page"], "excerpt": edge["excerpt"],
    }) for edge in graph]
    ensure_document_search(http, prefix, document, role,
                           all(row and row["publicationStatus"] == "published" for row in graph_rows))
    if not all(graph_rows):
        ids = request(http, "POST", prefix + "/graph-fixtures/import", json={"batchId": batch, "edges": graph}).json()["ids"]
        graph_rows = [row for row in read(http, prefix)["facts"] if row["id"] in ids]
        check(len(graph_rows) == len(graph), "关系样例导入后事实数不一致")
    approve(http, prefix, graph_rows)

    path = prefix + "/graph/index"

    def indexed(status):
        check(status["enabled"], "样例企业图索引未启用")
        if status["queued"] or any(run["status"] == "building" for run in status["runs"]):
            return False
        check(any(run["active"] and run["status"] == "ready" for run in status["runs"]), "样例图索引未成功")
        return True

    status = wait_for(lambda: read(http, path), indexed, "图索引等待超时")
    if len([run for run in status["runs"] if run["status"] == "ready"]) < 2:
        request(http, "POST", path)
        status = wait_for(lambda: read(http, path), indexed, "图索引第二版本等待超时")
    versions = tuple(run["id"] for run in status["runs"] if run["status"] == "ready")
    check(len(versions) >= 2, "缺少两个可读的样例图索引版本")
    active = next(run["id"] for run in status["runs"] if run["active"] and run["status"] == "ready")
    seed = graph[0]["source"]
    result = read(http, prefix + "/graph/entities", params={"q": seed["key"]})
    entity = next((item["id"] for item in result["items"] if item["key"] == seed["key"]
                   and item["kind"] == seed["kind"]), None)
    check(entity and result["version"] == active, "活动索引未读回样例实体")
    neighborhood = read(http, prefix + "/graph/neighborhood", params={"entityId": entity, "depth": 2})
    evidence = {item["id"]: item["evidence"] for item in neighborhood["edges"]}
    check(neighborhood["version"] == active and all(
        row["id"] in evidence and all(evidence[row["id"]][key] == row[key] for key in
                                      ("documentId", "file", "page", "excerpt")) for row in graph_rows
    ), "活动索引未读回两跳样例原文")
    return graph_rows, entity, active, versions


def seed(http, fixture_id, company):
    case = MANIFEST["cases"][fixture_id]
    role = MANIFEST["roles"][case["role"]]
    include_graph = case.get("graph", False)
    file = case["pdf"]
    content = (ROOT / file).read_bytes()
    prefix = "/api/companies/" + quote(company, safe="")
    workspace = read(http, prefix)
    ensure_terms(http, prefix, company, workspace["terms"], role, include_graph)
    job, document = ensure_document(http, prefix, file, content)
    rows = read(http, prefix)["facts"]
    published, pending = [], []
    for fact in role["facts"]:
        row = find_fact(rows, document, extraction_fact(role, fact))
        check(row is not None, f"{file} 缺少样例抽取事实")
        if fact.get("publish"):
            published.append(row)
        else:
            check(row["status"] == "pending", f"{file} 的待审样例已被处理，保留已有状态")
            pending.append(row)
    approve(http, prefix, published)
    check_formal_readback(http, prefix, role, published)
    graph_rows, entity, active, versions = (
        ensure_graph(http, prefix, fixture_id, document, role, rows) if include_graph else ([], None, None, ())
    )
    return CompanyFixture(
        company, case["role"], role["identifier"], job, document, file, sha256(content).hexdigest(),
        tuple(row["id"] for row in published), tuple(row["id"] for row in pending),
        tuple(Evidence(row["id"], file, row["page"], row["excerpt"]) for row in published + pending + graph_rows),
        tuple(row["id"] for row in graph_rows), entity, active, versions,
    )


def ensure_fixtures(client, fixture_ids: tuple[str, ...]) -> FixtureState:
    """The caller supplies for_company(fixture_id) -> (company_id, authenticated httpx.Client)."""
    check(set(fixture_ids).issubset(FIXTURE_IDS), "未知样例标识")
    bindings = {fixture_id: client.for_company(fixture_id) for fixture_id in dict.fromkeys(fixture_ids)}
    companies = [company for company, _ in bindings.values()]
    check(len(companies) == len(set(companies)), "多个样例目标不能归属同一企业")
    return FixtureState(VERSION, {
        fixture_id: seed(http, fixture_id, company)
        for fixture_id, (company, http) in bindings.items()
    })
