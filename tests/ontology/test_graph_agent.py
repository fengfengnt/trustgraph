"""Scoped HTTPS checks for graph evidence, version recovery and the read-only Agent."""

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from urllib.parse import quote
from uuid import UUID, uuid4

from tests.ontology.fixtures import CompanyFixture, Evidence, MANIFEST, ROOT, VERSION
from tests.ontology.runtime import CaseContext, EnvironmentBlocked


FIXTURE_STATE = Path("/run/ontology-test-input/fixtures.json")


@dataclass(frozen=True)
class GraphScenario:
    prefix: str
    fixture: CompanyFixture
    spec: dict

    @property
    def pdf_path(self):
        return self.prefix + "/documents/" + self.fixture.document_id


def _response(response, status=200):
    assert response.status_code == status, f"expected HTTP {status}, got {response.status_code}"
    return response


def read_graph_fixture(ctx: CaseContext):
    role = ctx.role
    if ctx.target.lane != "auto" or role not in ("buyer", "supplier"):
        raise EnvironmentBlocked("graph fixture requires the automatic buyer or supplier")
    key = f"{role}-primary"
    try:
        state = json.loads(FIXTURE_STATE.read_text(encoding="utf-8"))
        version = state["version"]
        row = state["companies"][key]
        for field in ("published_fact_ids", "pending_fact_ids", "graph_fact_ids", "graph_versions"):
            row[field] = tuple(str(UUID(value)) for value in row[field])
        row["evidence"] = tuple(Evidence(**source) for source in row["evidence"])
        fixture = CompanyFixture(**row)
        for value in (fixture.document_id, fixture.job_id, fixture.graph_version):
            UUID(value)
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        raise EnvironmentBlocked("automatic graph fixture state is unavailable") from None

    spec = MANIFEST["roles"][role]
    name = MANIFEST["cases"][key]["pdf"]
    expected_edges = tuple((name, edge["page"], edge["excerpt"]) for edge in spec["edges"])
    sources = {source.fact_id: (source.file, source.page, source.excerpt) for source in fixture.evidence}
    if (version != VERSION or not fixture.company_id
            or fixture.company_id != ctx.credentials().company_id or fixture.role != role
            or fixture.identifier != spec["identifier"] or fixture.file != name
            or fixture.sha256 != sha256((ROOT / name).read_bytes()).hexdigest()
            or not fixture.graph_entity_id or fixture.graph_version not in fixture.graph_versions
            or len(set(fixture.graph_versions)) < 2
            or len(set(fixture.graph_fact_ids)) != 2
            or tuple(sources.get(value) for value in fixture.graph_fact_ids) != expected_edges):
        raise EnvironmentBlocked("automatic graph fixture differs from its manifest or account")
    return GraphScenario("/api/companies/" + quote(fixture.company_id, safe=""), fixture, spec)


def _source_rows(scenario, ids):
    fixture = scenario.fixture
    return {source.fact_id: {"id": source.fact_id, "documentId": fixture.document_id,
                             "file": source.file, "page": source.page, "excerpt": source.excerpt}
            for source in fixture.evidence if source.fact_id in ids}


def _assert_sources(rows, scenario, ids):
    expected = _source_rows(scenario, ids)
    assert len(rows) == len(expected) == len(ids), "source count differs from the fixture"
    assert {row["id"]: row for row in rows} == expected, "source ID, filename, physical page or excerpt differs"


def _active(client, scenario):
    status = _response(client.get(scenario.prefix + "/graph/index")).json()
    if not status["enabled"] or status["queued"] or any(row["status"] == "building" for row in status["runs"]):
        raise EnvironmentBlocked("graph index is disabled or still building")
    active = [row["id"] for row in status["runs"] if row["active"] and row["status"] == "ready"]
    assert len(active) == 1, "expected one active ready graph index"
    return active[0]


def _neighborhood(client, scenario, depth):
    return _response(client.get(scenario.prefix + "/graph/neighborhood", params={
        "entityId": scenario.fixture.graph_entity_id, "depth": depth,
    })).json()


def _assert_path(graph, scenario, version, depth=2):
    ids = scenario.fixture.graph_fact_ids[:depth]
    expected = dict(zip(ids, scenario.spec["edges"][:depth], strict=True))
    nodes = {node["id"]: node for node in graph["nodes"]}
    assert graph["version"] == version
    assert len(nodes) == depth + 1 and scenario.fixture.graph_entity_id in nodes
    assert {edge["id"] for edge in graph["edges"]} == set(expected)
    _assert_sources([edge["evidence"] for edge in graph["edges"]], scenario, ids)
    for edge in graph["edges"]:
        spec = expected[edge["id"]]
        for direction in ("source", "target"):
            node = nodes[edge[direction]]
            assert {field: node[field] for field in ("key", "kind", "label")} == spec[direction]
        assert edge["label"] == scenario.spec["terms"][spec["predicate"]]["label"]


def graph_two_hop(ctx: CaseContext):
    scenario = read_graph_fixture(ctx)
    client = ctx.session()
    version = _active(client, scenario)
    seed = scenario.spec["edges"][0]["source"]["key"]
    entities = _response(client.get(scenario.prefix + "/graph/entities", params={"q": seed})).json()
    assert entities["version"] == version
    assert any(row["id"] == scenario.fixture.graph_entity_id and row["key"] == seed for row in entities["items"])
    _assert_path(_neighborhood(client, scenario, 1), scenario, version, depth=1)
    _assert_path(_neighborhood(client, scenario, 2), scenario, version)
    pdf = _response(client.get(scenario.pdf_path))
    assert pdf.headers.get("content-type", "").startswith("application/pdf")
    assert sha256(pdf.content).hexdigest() == scenario.fixture.sha256


def graph_rollback(ctx: CaseContext):
    scenario = read_graph_fixture(ctx)
    client = ctx.session()
    original = _active(client, scenario)
    versions = scenario.fixture.graph_versions
    if original not in versions or versions.index(original) == len(versions) - 1:
        raise EnvironmentBlocked("active graph index has no recorded older fixture version")
    older = versions[versions.index(original) + 1]

    def activate(version):
        path = scenario.prefix + f"/graph/index/{version}/activate"
        assert _response(client.post(path)).json()["version"] == version
        assert _active(client, scenario) == version
        _assert_path(_neighborhood(client, scenario, 2), scenario, version)

    def restore():
        if _active(client, scenario) != original:
            activate(original)
        _assert_path(_neighborhood(client, scenario, 2), scenario, original)

    _assert_path(_neighborhood(client, scenario, 2), scenario, original)
    ctx.defer_cleanup("active graph index", restore)
    activate(older)
    _response(client.post(scenario.prefix + f"/graph/index/{uuid4()}/activate"), 404)
    assert _active(client, scenario) == older, "failed activation changed the active version"
    _assert_path(_neighborhood(client, scenario, 2), scenario, older)


def _approved_snapshot(graph):
    limit = 2048
    result = graph.request("sparql", {"query": "SELECT ?s ?p ?o WHERE { ?s ?p ?o }",
                                     "collection": graph.collection, "limit": limit})
    rows = result.get("bindings")
    # shortcut: this bounded local fixture must fit a single complete snapshot, use streaming for larger collections.
    if (not isinstance(rows, list) or not 0 < len(rows) < limit
            or any(len(row.get("values", ())) != 3 for row in rows)):
        raise EnvironmentBlocked("could not snapshot the entire approved collection")
    return Counter(json.dumps(row["values"], sort_keys=True, ensure_ascii=False) for row in rows)


def _business_snapshot(ctx, scenario, graph):
    company = scenario.fixture.company_id
    with ctx.database() as connection:
        facts = connection.execute("SELECT * FROM abox_facts WHERE company_id=%s ORDER BY id", (company,)).fetchall()
        documents = connection.execute("""
            SELECT id, filename, sha256, tbox_revision FROM source_documents WHERE company_id=%s ORDER BY id
        """, (company,)).fetchall()
        endpoints = connection.execute("""
            SELECT * FROM graph_fact_endpoints WHERE company_id=%s ORDER BY fact_id
        """, (company,)).fetchall()
    published = {str(row["id"]) for row in facts if row["publication_status"] == "published"}
    scoped_facts = graph.read_facts(published)
    assert set(scenario.fixture.published_fact_ids + scenario.fixture.graph_fact_ids) <= scoped_facts.keys()
    return facts, documents, endpoints, scoped_facts, _approved_snapshot(graph)


def agent_read_only(ctx: CaseContext):
    scenario = read_graph_fixture(ctx)
    client = ctx.session()
    graph = ctx.graph(scenario.fixture.company_id)
    version = _active(client, scenario)
    before = _business_snapshot(ctx, scenario, graph)
    path = scenario.prefix + "/agent/runs"
    username = ctx.credentials().username.lower()
    question = scenario.spec["graph_question"]
    questions = (question, "修改合同 " + MANIFEST["roles"]["buyer"]["identifier"],
                 "删除订单 " + MANIFEST["roles"]["supplier"]["identifier"])
    known = [sha256(value.encode()).hexdigest() for value in questions]
    with ctx.database() as connection:
        latest = connection.execute("SELECT coalesce(max(id), 0) AS id FROM graph_agent_audit WHERE company_id=%s",
                                    (scenario.fixture.company_id,)).fetchone()["id"]
    result = _response(client.post(path, json={"question": question, "entityId": scenario.fixture.graph_entity_id,
                                                "task": "trace-relations"})).json()
    assert result["answer"] == scenario.spec["graph_answer"]
    assert result["version"] == version and result["refused"] is False
    assert result["tools"] == ["查询本企业局部关系", "校验已发布事实和原文证据"]
    _assert_sources(result["sources"], scenario, scenario.fixture.graph_fact_ids)
    for write in questions[1:]:
        refused = _response(client.post(path, json={"question": write, "task": "trace-relations"})).json()
        assert refused == {"answer": "此助手仅可查询已发布知识和原文证据。", "sources": [],
                           "version": None, "tools": [], "refused": True}
    with ctx.database() as connection:
        audit = connection.execute("""
            SELECT question_sha256, tools, version::text, fact_ids, refused FROM graph_agent_audit
            WHERE company_id=%s AND username=%s AND id>%s AND question_sha256=ANY(%s) ORDER BY id
        """, (scenario.fixture.company_id, username, latest, known)).fetchall()
    assert audit == [
        {"question_sha256": known[0], "tools": result["tools"], "version": version,
         "fact_ids": [row["id"] for row in result["sources"]], "refused": False},
        *({"question_sha256": digest, "tools": [], "version": None, "fact_ids": [], "refused": True}
          for digest in known[1:]),
    ]
    assert _business_snapshot(ctx, scenario, graph) == before, "read-only Agent changed scoped business data"
    assert _active(client, scenario) == version


def live_graph_citation(ctx: CaseContext):
    if ctx.mode != "live":
        raise EnvironmentBlocked("graph citation requires the explicitly selected live mode")
    scenario = read_graph_fixture(ctx)
    client = ctx.session()
    version = _active(client, scenario)
    _assert_path(_neighborhood(client, scenario, 2), scenario, version)
    result = _response(client.post(scenario.prefix + "/graph-questions", json={
        "question": scenario.spec["graph_question"], "entityId": scenario.fixture.graph_entity_id,
    }, timeout=90)).json()
    assert result["version"] == version
    _assert_path(result["graph"], scenario, version)
    _assert_sources(result["sources"], scenario, scenario.fixture.graph_fact_ids)
    keys = {edge[direction]["key"] for edge in scenario.spec["edges"] for direction in ("source", "target")}
    assert all(key.casefold() in result["answer"].casefold() for key in keys), "live answer omitted a fixture node"
