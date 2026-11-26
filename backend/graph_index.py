import json
import logging
import os
import time
from hashlib import sha256
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from auth import database, require_company
from facts_search import FACT_FROM, FACT_SELECT, normalize_identifier, verified_facts
from trustgraph_client import TrustGraph, TrustGraphError, fact_uri, literal, ref, triple

router = APIRouter(prefix="/api/companies/{company}", dependencies=[Depends(require_company)])
ENTITY_PREFIX = "urn:yunhe:graph-entity:"
REL = "urn:yunhe:graph-relation:"
PAIRS = {
    "采购商": {("supplier", "category"), ("category", "contract")},
    "供应商": {("batch", "order"), ("order", "acceptance")},
}
LEASE = 300
MAX_EDGES = 20
log = logging.getLogger(__name__)


def graph_enabled(company):
    return company in os.getenv("GRAPH_ENABLED_COMPANIES", "").split()


def require_graph(company):
    if not graph_enabled(company):
        raise HTTPException(503, "当前企业未启用隔离图谱验收")


def entity_id(company, kind, key):
    raw = json.dumps([company, kind, key], ensure_ascii=False, separators=(",", ":"))
    return ENTITY_PREFIX + sha256(raw.encode()).hexdigest()


def match_entity(row):
    term = row.get("entity", {})
    return term.get("i") if term.get("t") == "i" else term.get("v") if term.get("t") == "l" else None


class Entity(BaseModel):
    kind: Literal["supplier", "category", "contract", "batch", "order", "acceptance"]
    key: str = Field(min_length=1, max_length=96)
    label: str = Field(min_length=1, max_length=120)


class SampleEdge(BaseModel):
    recordId: str = Field(min_length=1, max_length=100)
    documentId: UUID
    page: int = Field(ge=1, le=8)
    excerpt: str = Field(min_length=1, max_length=450)
    source: Entity
    target: Entity
    classIri: str = Field(max_length=200)
    predicateIri: str = Field(max_length=200)


class Samples(BaseModel):
    batchId: UUID
    edges: list[SampleEdge] = Field(min_length=1, max_length=MAX_EDGES)


@router.post("/graph-fixtures/import", status_code=202)
def import_samples(company: str, sample: Samples):
    require_graph(company)
    if company not in os.getenv("GRAPH_FIXTURE_COMPANIES", "").split():
        raise HTTPException(403, "只在隔离验收公司开放样例导入")
    ids = []
    with database() as connection:
        role = connection.execute("SELECT role FROM companies WHERE id=%s FOR UPDATE", (company,)).fetchone()["role"]
        terms = {row["iri"]: row for row in connection.execute(
            "SELECT iri,kind,label FROM tbox_terms WHERE company_id=%s", (company,),
        ).fetchall()}
        for edge in sample.edges:
            source, target = edge.source, edge.target
            source_key, target_key = normalize_identifier(source.key), normalize_identifier(target.key)
            if not source_key or not target_key or (source.kind, target.kind) not in PAIRS.get(role, set()):
                raise HTTPException(422, "样例只接受当前企业角色的固定关系和有效编号")
            cls, prop = terms.get(edge.classIri, {}), terms.get(edge.predicateIri, {})
            if cls.get("kind") != "class" or prop.get("kind") != "relation":
                raise HTTPException(422, "样例需要当前 TBox 中的类和关系定义")
            chunks = connection.execute("""
                SELECT text FROM document_chunks WHERE (company_id,document_id,page)=(%s,%s,%s) ORDER BY position
            """, (company, edge.documentId, edge.page)).fetchall()
            if not chunks:
                raise HTTPException(404, "本企业原文页尚未完成解析")
            page_text = " ".join(" ".join(row["text"].split()) for row in chunks)
            excerpt = " ".join(edge.excerpt.split())
            if excerpt not in page_text or not all(key.casefold() in excerpt.casefold() for key in (source.key, target.key)):
                raise HTTPException(422, "原文证据必须出现在指定页并包含关系两端的业务编号")
            payload = edge.model_dump(mode="json")
            signature = sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
            ident = uuid5(NAMESPACE_URL, json.dumps([company, str(sample.batchId), edge.recordId, edge.predicateIri]))
            existing = connection.execute("""
                SELECT fixture_signature FROM graph_fact_endpoints WHERE (company_id,fact_id)=(%s,%s)
            """, (company, ident)).fetchone()
            if existing:
                if existing["fixture_signature"] != signature:
                    raise HTTPException(409, "同一批次和记录已使用不同内容导入")
            else:
                connection.execute("""
                    INSERT INTO abox_facts(company_id,id,document_id,subject,subject_type,predicate,
                        predicate_iri,predicate_kind,object,page,excerpt)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,'relation',%s,%s,%s)
                """, (company, ident, edge.documentId, source_key, edge.classIri, prop["label"],
                      edge.predicateIri, target_key, edge.page, excerpt))
                connection.execute("""
                    INSERT INTO graph_fact_endpoints(company_id,fact_id,source_type,source_key,source_label,
                        target_type,target_key,target_label,fixture_signature)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, (company, ident, source.kind, source_key, source.label,
                      target.kind, target_key, target.label, signature))
            ids.append(ident)
    return {"ids": list(dict.fromkeys(ids))}


def queue_index(connection, company):
    connection.execute("""
        INSERT INTO graph_index_queue(company_id) VALUES (%s)
        ON CONFLICT(company_id) DO UPDATE SET requested_at=now(),revision=graph_index_queue.revision+1
    """, (company,))


def after_publication(connection, company, ids):
    if graph_enabled(company) and connection.execute("""
        SELECT 1 FROM graph_fact_endpoints WHERE company_id=%s AND fact_id=ANY(%s) LIMIT 1
    """, (company, ids)).fetchone():
        queue_index(connection, company)


@router.post("/graph/index", status_code=202)
def rebuild(company: str):
    require_graph(company)
    with database() as connection:
        queue_index(connection, company)
    return {"queued": True}


@router.get("/graph/index")
def index_status(company: str):
    if not graph_enabled(company):
        return {"enabled": False, "queued": False, "runs": []}
    with database() as connection:
        runs = connection.execute("""
            SELECT id,status,active,error,node_count,edge_count,created_at FROM graph_index_runs
            WHERE company_id=%s ORDER BY created_at DESC LIMIT 10
        """, (company,)).fetchall()
        queued = connection.execute("SELECT 1 FROM graph_index_queue WHERE company_id=%s", (company,)).fetchone()
    return {"enabled": True, "queued": bool(queued), "runs": runs}


@router.post("/graph/index/{version}/activate")
def activate_index(company: str, version: UUID):
    require_graph(company)
    with database() as connection:
        run = connection.execute("""
            SELECT status,collection,nodes,evidence FROM graph_index_runs WHERE (company_id,id)=(%s,%s)
        """, (company, version)).fetchone()
    if not run:
        raise HTTPException(404, "图索引版本不存在")
    api = TrustGraph(company)
    if run["status"] != "ready" or not run["nodes"] or not run["evidence"] or run["collection"] not in api.collection_names():
        raise HTTPException(409, "该索引版本未就绪")
    vector = api.embed([run["nodes"][0]["label"]])[0]
    if not read_index(api, run["collection"], run["evidence"], run["nodes"], vector):
        raise HTTPException(409, "旧版本的关系或向量读回失败，当前版本保持活动")
    with database() as connection:
        connection.execute("SELECT 1 FROM companies WHERE id=%s FOR UPDATE", (company,))
        set_active(connection, company, version)
    return {"version": version}


def set_active(connection, company, version):
    connection.execute("UPDATE graph_index_runs SET active=false WHERE company_id=%s AND active", (company,))
    connection.execute("UPDATE graph_index_runs SET active=true WHERE (company_id,id)=(%s,%s)", (company, version))


def graph_edges(connection, company, ids=None):
    filters = " AND f.id=ANY(%s)" if ids is not None else ""
    args = (company, ids) if ids is not None else (company,)
    return connection.execute(FACT_SELECT + """,
        g.source_type,g.source_key,g.source_label,g.target_type,g.target_key,g.target_label
    """ + FACT_FROM + """
        JOIN graph_fact_endpoints g ON (g.company_id,g.fact_id)=(f.company_id,f.id)
        WHERE f.company_id=%s AND f.status='approved' AND f.publication_status='published'
    """ + filters + f" ORDER BY f.id LIMIT {MAX_EDGES + 1}", args).fetchall()


def nodes_for(company, edge):
    return tuple({
        "id": entity_id(company, edge[f"{side}_type"], edge[f"{side}_key"]),
        "kind": edge[f"{side}_type"], "key": edge[f"{side}_key"], "label": edge[f"{side}_label"],
    } for side in ("source", "target"))


def read_index(api, collection, evidence, nodes, vector):
    result = api.request("sparql", {"collection": collection, "limit": MAX_EDGES + 1, "query":
        f"SELECT ?f ?a ?b WHERE {{?f <{REL}from> ?a; <{REL}to> ?b.}}"})
    actual = {tuple(term.get("i") for term in row["values"]) for row in result.get("bindings", [])}
    matched = api.request("graph-embeddings", {"collection": collection,"vector":vector,"limit":len(nodes)})
    return set(map(tuple, evidence)) == actual and {node["id"] for node in nodes} <= {
        match_entity(row) for row in matched.get("entities", [])
    }


def publish_index(company, collection, edges):
    api = TrustGraph(company)
    if collection == api.collection:
        raise TrustGraphError("图检索集合不能与正式集合相同")
    valid = verified_facts(api, edges)
    if not edges or len(edges) != len(valid):
        raise TrustGraphError("当前图索引缺少可信的已发布关系")
    if len(edges) > MAX_EDGES:
        raise TrustGraphError("此隔离验收图最多支持 20 条关系")
    api._post("/api/v1/collection-management",
              {"operation":"update-collection","collection":collection,"name":"Isolated graph index"},
              "图索引集合配置", timeout=10)
    nodes = {}
    triples = []
    for row in edges:
        left,right = nodes_for(company, row)
        nodes.setdefault(left["id"], left)
        nodes.setdefault(right["id"], right)
        fact = fact_uri(row["id"])
        triples.extend([
            triple(left["id"], row["predicate_iri"], ref(right["id"])),
            triple(fact, REL + "from", ref(left["id"])),
            triple(fact, REL + "to", ref(right["id"])),
            triple(fact, REL + "label", literal(row["predicate"])),
        ])
    metadata = {"id": f"urn:yunhe:{collection}", "collection": collection}
    values = list(nodes.values())
    vectors = api.embed([f"{node['kind']} {node['key']} {node['label']}" for node in values])
    api.import_rows("triples", [{"metadata": metadata, "triples": triples}])
    api.import_rows("graph-embeddings", [{"metadata": metadata, "entities": [
        {"entity": ref(node["id"]), "vector": vector} for node, vector in zip(values, vectors)
    ]}])
    expected = [(fact_uri(edge["id"]), *(node["id"] for node in nodes_for(company, edge))) for edge in edges]
    for _ in range(12):
        if read_index(api, collection, expected, values, vectors[0]):
            return values, expected
        time.sleep(.8)
    raise TrustGraphError("图关系或向量未完成读回验证")


def run_graph_index_once():
    companies = os.getenv("GRAPH_ENABLED_COMPANIES", "").split()
    if not companies:
        return False
    with database() as connection:
        connection.execute("""
            UPDATE graph_index_runs SET status='failed',error='索引执行超时，可重试'
            WHERE status='building' AND created_at<=now()- %s * interval '1 second'
        """, (LEASE,))
        job = connection.execute("""
            UPDATE graph_index_queue SET claimed_at=now() WHERE company_id=(
                SELECT company_id FROM graph_index_queue WHERE company_id=ANY(%s) AND
                (claimed_at IS NULL OR claimed_at<=now() - %s * interval '1 second')
                ORDER BY requested_at LIMIT 1 FOR UPDATE SKIP LOCKED
            ) RETURNING *
        """, (companies, LEASE)).fetchone()
        if not job:
            return False
        company = job["company_id"]
        rows = graph_edges(connection, company)
        version = uuid4()
        collection = f"ontology-relations-{version.hex}"
        fingerprint = sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()
        connection.execute("""
            INSERT INTO graph_index_runs(company_id,id,collection,source_sha256) VALUES (%s,%s,%s,%s)
        """, (company, version, collection, fingerprint))
    nodes, evidence = [], []
    error = None
    try:
        nodes, evidence = publish_index(company, collection, rows)
    except (TrustGraphError, KeyError, ValueError, TypeError) as exc:
        log.warning("Graph index %s failed: %s", version, type(exc).__name__)
        error = str(exc) if isinstance(exc, TrustGraphError) else "图索引返回异常格式"
    with database() as connection:
        locked = connection.execute("SELECT 1 FROM companies WHERE id=%s FOR UPDATE", (company,)).fetchone()
        if not locked:
            return True
        queue = connection.execute("SELECT * FROM graph_index_queue WHERE company_id=%s FOR UPDATE", (company,)).fetchone()
        if not queue or queue["claimed_at"] != job["claimed_at"]:
            return True
        result = connection.execute("""
            UPDATE graph_index_runs SET status=%s,error=%s,nodes=%s,evidence=%s,node_count=%s,edge_count=%s
            WHERE (company_id,id)=(%s,%s) AND status='building'
        """, ("failed" if error else "ready", error, Jsonb(nodes), Jsonb(evidence), len(nodes), len(rows), company, version))
        if queue["revision"] == job["revision"]:
            connection.execute("DELETE FROM graph_index_queue WHERE company_id=%s", (company,))
            if result.rowcount and not error:
                set_active(connection, company, version)
        else:
            connection.execute("UPDATE graph_index_queue SET claimed_at=NULL WHERE company_id=%s", (company,))
    return True
