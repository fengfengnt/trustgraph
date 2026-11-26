import json
from collections import defaultdict
from typing import Literal
from unicodedata import normalize
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, field_validator

from auth import current_user, database
from document_jobs import document_jobs_enabled
from document_search import COLLECTION as DOCUMENT_COLLECTION, FLOW as DOCUMENT_FLOW, document_search_enabled
from trustgraph_client import TrustGraph, TrustGraphError

CompanyType = Literal["buyer", "supplier"]
ROLES = {"buyer": "采购商", "supplier": "供应商"}


def require_platform_admin(user=Depends(current_user)):
    if user["role"] != "platform_admin":
        raise HTTPException(403, "仅平台超级管理员可管理通用模板")
    return user


router = APIRouter(prefix="/api/templates/{company_type}", dependencies=[Depends(require_platform_admin)])


def text_key(value):
    return " ".join(normalize("NFC", value).split())


def term_key(kind, label):
    return kind, text_key(label).casefold()


def candidate_id(company_type, kind, key):
    return uuid5(NAMESPACE_URL, json.dumps(["yunhe-ontology", company_type, kind, key], ensure_ascii=False))


def common_candidates(company_type, terms, facts, approved_terms=(), rejected=()):
    grouped_terms = defaultdict(list)
    for term in terms:
        if not term.get("inherited"):
            grouped_terms[term_key(term["kind"], term["label"])].append(term)
    eligible_terms = {term_key(term["kind"], term["label"]): term for term in approved_terms}
    candidates = []
    for key, rows in sorted(grouped_terms.items()):
        count = len({row["company_id"] for row in rows})
        if count < 2:
            continue
        ident = candidate_id(company_type, "tbox", key)
        if ident in rejected:
            continue
        definitions = {text_key(row["definition"]) for row in rows}
        term = {
            "id": str(ident), "kind": key[0], "label": min(text_key(row["label"]) for row in rows),
            "iri": f"urn:yunhe:template:{company_type}:term:{ident}",
            "definition": definitions.pop() if len(definitions) == 1 else "",
        }
        eligible_terms.setdefault(key, term)
        candidates.append({"id": ident, "kind": "tbox", "data": term, "company_count": count})

    grouped_facts = defaultdict(list)
    for fact in facts:
        subject_type = term_key("class", fact["subject_type"])
        predicate = term_key(fact["predicate_kind"], fact["predicate"])
        if subject_type in eligible_terms and predicate in eligible_terms:
            key = (subject_type, predicate, text_key(fact["subject"]), text_key(fact["object"]))
            grouped_facts[key].append(fact)
    for key, rows in sorted(grouped_facts.items()):
        count = len({row["company_id"] for row in rows})
        if count < 2 or len({row["doc_hash"] for row in rows}) < 2:
            continue
        class_term, property_term = (eligible_terms[item] for item in key[:2])
        ident = candidate_id(company_type, "abox", key)
        if ident in rejected:
            continue
        candidates.append({
            "id": ident, "kind": "abox", "company_count": count,
            "data": {
                "id": str(ident), "subject": key[2], "object": key[3],
                "classLabel": class_term["label"], "classIri": class_term["iri"],
                "predicate": property_term["label"], "predicateIri": property_term["iri"],
            },
        })
    return candidates


def lock_template(connection, company_type):
    connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("ontology-template:" + company_type,))


def latest_release(connection, company_type):
    return connection.execute("""
        SELECT version, snapshot, published_at FROM template_releases
        WHERE company_type=%s ORDER BY version DESC LIMIT 1
    """, (company_type,)).fetchone()


@router.get("")
def get_template(company_type: CompanyType):
    with database() as connection:
        candidates = connection.execute("""
            SELECT id, kind, data, company_count, status, decided_by, decided_at FROM template_candidates
            WHERE company_type=%s ORDER BY kind DESC, id
        """, (company_type,)).fetchall()
        release = latest_release(connection, company_type)
    return {"candidates": candidates, "release": release}


@router.post("/extract")
def extract(company_type: CompanyType):
    with database() as connection:
        lock_template(connection, company_type)
        role = ROLES[company_type]
        terms = connection.execute("""
            SELECT t.company_id, t.kind, t.label, t.definition, EXISTS (
                SELECT 1 FROM jsonb_array_elements(r.snapshot->'terms') AS term
                WHERE term->>'id'=t.id::text
            ) AS inherited
            FROM tbox_terms t JOIN companies c ON c.id=t.company_id
            LEFT JOIN template_releases r ON r.id=c.template_release_id WHERE c.role=%s
        """, (role,)).fetchall()
        facts = connection.execute("""
            SELECT f.company_id, cls.label AS subject_type, prop.kind AS predicate_kind,
                   prop.label AS predicate, f.subject, f.object, d.sha256 AS doc_hash
            FROM abox_facts f JOIN companies c ON c.id=f.company_id
            JOIN source_documents d ON (d.company_id,d.id)=(f.company_id,f.document_id)
            JOIN tbox_terms cls ON (cls.company_id,cls.iri)=(f.company_id,f.subject_type) AND cls.kind='class'
            JOIN tbox_terms prop ON (prop.company_id,prop.iri)=(f.company_id,f.predicate_iri)
                AND prop.kind=f.predicate_kind
            WHERE c.role=%s AND f.status='approved' AND f.publication_status='published'
        """, (role,)).fetchall()
        reviewed = connection.execute("""
            SELECT id,kind,status,data FROM template_candidates WHERE company_type=%s AND status<>'pending'
        """, (company_type,)).fetchall()
        rows = common_candidates(
            company_type, terms, facts,
            approved_terms=[row["data"] for row in reviewed if row["kind"] == "tbox" and row["status"] == "approved"],
            rejected={row["id"] for row in reviewed if row["status"] == "rejected"},
        )
        connection.execute("""
            DELETE FROM template_candidates WHERE company_type=%s AND status='pending' AND NOT(id=ANY(%s))
        """, (company_type, [row["id"] for row in rows]))
        with connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO template_candidates(id,company_type,kind,data,company_count) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT(id) DO UPDATE SET data=excluded.data,company_count=excluded.company_count
                WHERE template_candidates.status='pending'
            """, [
                (row["id"], company_type, row["kind"], Jsonb(row["data"]), row["company_count"]) for row in rows
            ])
    return get_template(company_type)


class Decision(BaseModel):
    decision: Literal["approved", "rejected"]


@router.patch("/candidates/{item_id}")
def review(company_type: CompanyType, item_id: UUID, decision: Decision, user=Depends(require_platform_admin)):
    with database() as connection:
        lock_template(connection, company_type)
        row = connection.execute("""
            SELECT status FROM template_candidates WHERE company_type=%s AND id=%s
        """, (company_type, item_id)).fetchone()
        if row is None:
            raise HTTPException(404, "候选项不存在")
        if row["status"] == decision.decision:
            return {"status": decision.decision}
        if row["status"] != "pending":
            raise HTTPException(409, "该候选项已完成审核")
        connection.execute("""
            UPDATE template_candidates SET status=%s,decided_by=%s,decided_at=now() WHERE id=%s
        """, (decision.decision, user["username"], item_id))
    return {"status": decision.decision}


@router.post("/publish")
def publish(company_type: CompanyType, user=Depends(require_platform_admin)):
    with database() as connection:
        lock_template(connection, company_type)
        rows = connection.execute("""
            SELECT kind,data FROM template_candidates WHERE company_type=%s AND status='approved' ORDER BY id
        """, (company_type,)).fetchall()
        terms = [row["data"] for row in rows if row["kind"] == "tbox"]
        facts = [row["data"] for row in rows if row["kind"] == "abox"]
        if not any(term["kind"] == "class" for term in terms):
            raise HTTPException(409, "请先采纳至少一个 TBox 类")
        iris = {term["iri"] for term in terms}
        if any(not {fact["classIri"], fact["predicateIri"]}.issubset(iris) for fact in facts):
            raise HTTPException(409, "请先采纳 ABox 所引用的类与关系或属性")
        snapshot = {"terms": terms, "facts": facts}
        latest = latest_release(connection, company_type)
        if latest and latest["snapshot"] == snapshot:
            return latest
        version = latest["version"] + 1 if latest else 1
        return connection.execute("""
            INSERT INTO template_releases(id,company_type,version,snapshot,published_by) VALUES (%s,%s,%s,%s,%s)
            RETURNING version,snapshot,published_at
        """, (uuid4(), company_type, version, Jsonb(snapshot), user["username"])).fetchone()


class NewCompany(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,38}[a-z0-9]$")
    name: str = Field(min_length=1, max_length=80)
    version: int = Field(gt=0)

    @field_validator("name", mode="before")
    @classmethod
    def trim_name(cls, value):
        return value.strip() if isinstance(value, str) else value


def dependency_report(company_type, company):
    checks = []

    def check(name, ok, detail):
        checks.append({"name": name, "ok": ok, "detail": detail})

    with database() as connection:
        release = connection.execute("""
            SELECT 1 FROM template_releases WHERE company_type=%s AND version=%s
        """, (company_type, company.version)).fetchone()
        duplicate = connection.execute("SELECT 1 FROM companies WHERE id=%s", (company.id,)).fetchone()
    check("模板版本", bool(release), "已发布版本" if release else "找不到该类型的已发布版本")
    check("公司标识", not duplicate, "可用" if not duplicate else "公司标识已存在")
    try:
        api = TrustGraph(company.id)
    except TrustGraphError as error:
        check("企业工作空间配置", False, str(error))
        return {"ready": False, "checks": checks}
    check("企业工作空间配置", True, "已确认独立配置")
    try:
        flows, collections = api.flow_names(), api.collection_names()
        check("正式工作流", api.flow in flows, f"配置工作流 {api.flow}")
        check("正式集合", api.collection in collections, f"配置集合 {api.collection}")
        if api.flow in flows and api.collection in collections:
            api._post(f"/api/v1/flow/{api.flow}/service/sparql",
                      {"query": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1", "collection": api.collection},
                      "开户查询校验", timeout=10)
            api.import_rows("triples", [])
            check("正式读写权限", True, "正式查询和写入通道鉴权握手通过，未写入三元组")
        if document_jobs_enabled(company.id):
            ready = "ontology-docling-parse" in flows and "ontology-docling-staging" in collections
            if ready:
                api.library("list-documents", **{"limit": 1})
            check("隔离解析依赖", ready, "已预置解析 Flow、暂存集合与 Librarian 权限" if ready else "缺少隔离解析 Flow 或暂存集合")
        if document_search_enabled(company.id):
            ready = DOCUMENT_FLOW in flows and DOCUMENT_COLLECTION in collections and api.collection != DOCUMENT_COLLECTION
            if ready:
                api.flow = DOCUMENT_FLOW
                api.import_rows("document-embeddings", [])
            check("原文索引依赖", ready, "原文索引 Flow 与集合已预置" if ready else "原文索引 Flow 或集合未就绪")
    except (TrustGraphError, KeyError, TypeError):
        check("TrustGraph 依赖访问", False, "工作空间凭据、读取或写入通道握手检查失败")
    return {"ready": all(item["ok"] for item in checks), "checks": checks}


@router.post("/onboard/check")
def check_onboard(company_type: CompanyType, company: NewCompany):
    return dependency_report(company_type, company)


@router.post("/onboard", status_code=201)
def onboard(company_type: CompanyType, company: NewCompany):
    report = dependency_report(company_type, company)
    if not report["ready"]:
        raise HTTPException(422, {"message": "初始化依赖未通过，请重新检查", "checks": report["checks"]})
    try:
        with database() as connection:
            release = connection.execute("""
                SELECT id,snapshot FROM template_releases WHERE company_type=%s AND version=%s
            """, (company_type, company.version)).fetchone()
            if release is None:
                raise HTTPException(404, "该类型的已发布模板版本不存在")
            TrustGraph(company.id)
            created = connection.execute("""
                INSERT INTO companies(id,name,role,template_release_id) VALUES (%s,%s,%s,%s) RETURNING id,name,role
            """, (company.id, company.name, ROLES[company_type], release["id"])).fetchone()
            with connection.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO tbox_terms(company_id,id,kind,label,iri,definition) VALUES (%s,%s,%s,%s,%s,%s)
                """, [
                    (company.id, term["id"], term["kind"], term["label"], term["iri"], term["definition"])
                    for term in release["snapshot"]["terms"]
                ])
    except psycopg.errors.UniqueViolation as error:
        raise HTTPException(409, "公司标识已存在") from error
    return created
