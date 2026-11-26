import re
from hashlib import sha256
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field
from rdflib import OWL, RDF, RDFS, Graph, Literal, URIRef

from auth import current_user, database, require_company

router = APIRouter(prefix="/api/companies/{company}/tbox-imports", dependencies=[Depends(require_company)])
MAX_BYTES = 256 * 1024
MAX_TRIPLES = 4000
KINDS = {OWL.Class: "class", RDFS.Class: "class", OWL.ObjectProperty: "relation", OWL.DatatypeProperty: "attribute"}
FIELDS = ("kind", "label", "iri", "definition")
RETURN_FIELDS = "id,filename,base_revision AS revision,status,changes,warnings,applied_revision"


class LimitedGraph(Graph):
    def add(self, triple):
        if len(self) >= MAX_TRIPLES:
            raise ValueError("TBox triple limit")
        return super().add(triple)


def best_label(values):
    literals = [value for value in values if isinstance(value, Literal) and str(value).strip()]
    priorities = lambda term: (0 if (term.language or "").lower().startswith("zh") else 1 if not term.language else 2,
                               term.language or "", str(term))
    return str(min(literals, key=priorities)).strip() if literals else ""


def parse_terms(filename, raw):
    file_type = filename.rsplit(".", 1)[-1].lower()
    file_format = {"ttl": "turtle", "owl": "xml"}.get(file_type)
    if not file_format or not raw or len(raw) > MAX_BYTES:
        raise HTTPException(422, "请选择最多 256 KB 的 Turtle 或 RDF/XML OWL 文件")
    try:
        source = raw.decode("utf-8-sig")
        if file_format == "xml" and re.search(r"<!\s*(?:DOCTYPE|ENTITY)", source, re.I):
            raise ValueError("XML DTD and external entities are disabled")
        graph = LimitedGraph().parse(data=source, format=file_format, publicID="urn:yunhe:tbox-import")
    except Exception as error:
        raise HTTPException(422, "本体文件无法安全解析，或超出三元组上限") from error
    warnings = sorted({
        f"不导入谓词 {predicate}" for _, predicate, _ in graph if predicate not in (RDF.type, RDFS.label, RDFS.comment)
    })
    terms = []
    entities = {subject for subject, _, rdf_type in graph.triples((None, RDF.type, None)) if rdf_type in KINDS}
    for entity in sorted(entities, key=str):
        iri = str(entity)
        kinds = {KINDS[rdf_type] for rdf_type in graph.objects(entity, RDF.type) if rdf_type in KINDS}
        if (not isinstance(entity, URIRef) or len(kinds) != 1 or not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", iri) or len(iri) > 200
                or re.search(r'[\s<>"{}|^\\`]', iri)):
            warnings.append(f"无法导入非命名或类型冲突的项 {iri[:200]}")
            continue
        label = best_label(graph.objects(entity, RDFS.label)) or iri.rsplit("/", 1)[-1].rsplit("#", 1)[-1].rsplit(":", 1)[-1]
        definition = best_label(graph.objects(entity, RDFS.comment))
        if not label or len(label) > 80 or len(definition) > 1000:
            warnings.append(f"名称或定义超过长度限制 {iri}")
            continue
        terms.append({"kind": kinds.pop(), "iri": iri, "label": label, "definition": definition})
    if any(rdf_type not in KINDS and rdf_type != OWL.Ontology for rdf_type in graph.objects(None, RDF.type)):
        warnings.append("包含当前模型不支持的 RDF 类型或 OWL 公理")
    return terms, warnings[:100]


@router.post("", status_code=201)
def preview(company: str, file: UploadFile):
    raw = file.file.read(MAX_BYTES + 1)
    name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1][-180:]
    terms, warnings = parse_terms(name, raw)
    with database() as connection:
        revision = connection.execute("SELECT tbox_revision FROM companies WHERE id=%s FOR SHARE",
                                      (company,)).fetchone()["tbox_revision"]
        existing = {row["iri"]: row for row in connection.execute("""
            SELECT id::text AS id,kind,label,iri,definition FROM tbox_terms WHERE company_id=%s
        """, (company,)).fetchall()}
        changes = []
        for term in terms:
            before = existing.get(term["iri"])
            if before is None:
                operation = "add"
            elif before["kind"] != term["kind"]:
                operation = "conflict"
            elif all(before[key] == term[key] for key in FIELDS):
                operation = "unchanged"
            else:
                operation = "update"
            changes.append({"iri": term["iri"], "operation": operation, "before": before, "after": term})
        return connection.execute(f"""
            INSERT INTO tbox_imports(company_id,id,filename,sha256,base_revision,changes,warnings)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {RETURN_FIELDS}
        """, (company, uuid4(), name, sha256(raw).hexdigest(), revision, Jsonb(changes), Jsonb(warnings))).fetchone()


@router.get("/{import_id}")
def detail(company: str, import_id: UUID):
    with database() as connection:
        item = connection.execute(f"SELECT {RETURN_FIELDS} FROM tbox_imports WHERE company_id=%s AND id=%s",
                                  (company, import_id)).fetchone()
    if not item:
        raise HTTPException(404, "本体导入草稿不存在")
    return item


@router.get("")
def history(company: str):
    with database() as connection:
        return connection.execute("""
            SELECT id,filename,status,applied_revision FROM tbox_imports WHERE company_id=%s
            ORDER BY created_at DESC,id LIMIT 25
        """, (company,)).fetchall()


@router.post("/{import_id}/reverse", status_code=201)
def reverse_preview(company: str, import_id: UUID):
    with database() as connection:
        source = connection.execute("""
            SELECT * FROM tbox_imports WHERE (company_id,id)=(%s,%s)
        """, (company, import_id)).fetchone()
        if not source:
            raise HTTPException(404, "本体导入记录不存在")
        revision = connection.execute("SELECT tbox_revision FROM companies WHERE id=%s FOR SHARE",
                                      (company,)).fetchone()["tbox_revision"]
        if source["status"] != "applied" or source["applied_revision"] != revision:
            raise HTTPException(409, "只能撤回当前修订的已采纳差异，后续修订需重新比对")
        selected = set(source["selected"])
        inverse = [
            {"iri":change["iri"], "operation":{"add":"remove","update":"update","remove":"add"}[change["operation"]],
             "before":change["after"], "after":change["before"]}
            for change in source["changes"] if change["iri"] in selected
        ]
        return connection.execute(f"""
            INSERT INTO tbox_imports(company_id,id,filename,sha256,base_revision,changes,warnings)
            VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING {RETURN_FIELDS}
        """, (company, uuid4(), ("撤回 " + source["filename"])[:180], source["sha256"], revision, Jsonb(inverse),
              Jsonb(["只能删除尚未被 TBox、事实或在途任务引用的定义。"]))).fetchone()


class Selection(BaseModel):
    iris: list[str] = Field(min_length=1, max_length=300)


@router.post("/{import_id}/apply")
def apply(company: str, import_id: UUID, selection: Selection, user=Depends(current_user)):
    selected = sorted(set(selection.iris))
    with database() as connection:
        draft = connection.execute("""
            SELECT * FROM tbox_imports WHERE company_id=%s AND id=%s FOR UPDATE
        """, (company, import_id)).fetchone()
        if not draft:
            raise HTTPException(404, "本体导入草稿不存在")
        if draft["status"] == "applied":
            if selected != draft["selected"]:
                raise HTTPException(409, "此导入已按其他选项确认")
            return {"revision": draft["applied_revision"], "count": len(selected)}
        revision = connection.execute("SELECT tbox_revision FROM companies WHERE id=%s FOR UPDATE",
                                      (company,)).fetchone()["tbox_revision"]
        if revision != draft["base_revision"]:
            raise HTTPException(409, "TBox 已变更，请重新预览差异")
        allowed = {row["iri"]: row for row in draft["changes"] if row["operation"] in {"add","update","remove"}}
        if not set(selected) <= allowed.keys():
            raise HTTPException(422, "只可应用草稿里可采纳的差异项")
        removals = [iri for iri in selected if allowed[iri]["operation"] == "remove"]
        for iri in removals:
            in_use = connection.execute("""
                SELECT EXISTS (
                    SELECT 1 FROM abox_facts WHERE company_id=%s AND (subject_type=%s OR predicate_iri=%s)
                ) OR EXISTS (
                    SELECT 1 FROM document_jobs WHERE company_id=%s AND terms @> %s
                    AND (status IN ('queued','running') OR result->>'extractionStatus' IN ('queued','running'))
                ) AS used
            """, (company,iri,iri,company,Jsonb([{"iri":iri}]))).fetchone()["used"]
            if in_use:
                raise HTTPException(409, f"定义仍被事实或在途任务使用，无法删除 {iri}")
        if removals:
            referenced = connection.execute("""
                SELECT 1 FROM tbox_terms removed
                JOIN tbox_terms retained ON retained.company_id=removed.company_id
                  AND removed.id IN (retained.source_class_id,retained.target_class_id,retained.owner_class_id)
                WHERE removed.company_id=%s AND removed.iri=ANY(%s) AND NOT (retained.iri=ANY(%s))
                LIMIT 1
            """, (company, removals, removals)).fetchone()
            if referenced:
                raise HTTPException(409, "类已被 TBox 关系或属性引用，请先解除引用")
            connection.execute("DELETE FROM tbox_terms WHERE company_id=%s AND iri=ANY(%s)", (company, removals))
        with connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO tbox_terms(company_id,id,kind,label,iri,definition)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT (company_id,iri) DO UPDATE SET label=excluded.label,definition=excluded.definition
            """, [(company, uuid4(), *(allowed[iri]["after"][key] for key in FIELDS))
                  for iri in selected if iri not in removals])
        revision += 1
        connection.execute("UPDATE companies SET tbox_revision=%s WHERE id=%s", (revision, company))
        connection.execute("""
            UPDATE tbox_imports SET status='applied',selected=%s,applied_revision=%s,applied_by=%s,applied_at=now()
            WHERE company_id=%s AND id=%s
        """, (Jsonb(selected), revision, user["username"], company, import_id))
    return {"revision": revision, "count": len(selected)}
