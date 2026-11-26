import logging
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field

from auth import current_user, database, require_company
from document_jobs import (JOB_FIELDS, ParsedDocument, queue_parse_job, read_upload,
                           require_job_submission, retry_parse_job)
from tbox_extraction import extract_batch, label_key
from tbox_terms import MAX_TERM_DEFINITION, advance_revision, read_terms, term_iri, write_term
from trustgraph_client import TrustGraph, TrustGraphError


router = APIRouter(prefix="/api/companies/{company}/tbox-document-batches", dependencies=[Depends(require_company)])
log = logging.getLogger(__name__)
MAX_FILES = 8
CLASS_REFS = {"sourceClassId", "targetClassId", "ownerClassId"}
STRUCTURE_FIELDS = ("sourceClassId", "targetClassId", "ownerClassId", "valueType")


def company_revision(connection, company, *, exclusive=False):
    lock = "FOR UPDATE" if exclusive else "FOR SHARE"
    row = connection.execute("SELECT tbox_revision FROM companies WHERE id=%s " + lock, (company,)).fetchone()
    if row is None:
        raise HTTPException(404, "公司不存在")
    return row["tbox_revision"]


def find_batch(connection, company, batch_id, *, edit=False):
    lock = "FOR UPDATE" if edit else "FOR SHARE"
    row = connection.execute("""
        SELECT id,status,job_ids,selected_jobs,tbox_revision,created_at,error
        FROM tbox_document_batches WHERE (company_id,id)=(%s,%s)
    """ + lock, (company, batch_id)).fetchone()
    if row is None:
        raise HTTPException(404, "TBox 提取批次不存在")
    return row


def batch_files(connection, company, ids, *, with_pages=False):
    fields = JOB_FIELDS + (",result" if with_pages else "")
    rows = connection.execute(f"""
        SELECT {fields} FROM document_jobs
        WHERE company_id=%s AND purpose='tbox' AND id=ANY(%s)
    """, (company, ids)).fetchall()
    by_id = {row["id"]: row for row in rows}
    return [by_id[id_] for id_ in ids if id_ in by_id]


@router.get("")
def list_batches(company: str, offset: int = Query(0, ge=0)):
    with database() as connection:
        return connection.execute("""
            SELECT b.id,b.status,b.created_at AS "createdAt",cardinality(b.job_ids) AS "fileCount",
                   j.filename AS "firstFilename",(
                    SELECT count(*) FROM tbox_document_candidates c
                    WHERE (c.company_id,c.batch_id)=(b.company_id,b.id) AND c.status='pending'
                   ) AS "pendingCount"
            FROM tbox_document_batches b
            LEFT JOIN document_jobs j ON (j.company_id,j.id)=(b.company_id,b.job_ids[1])
            WHERE b.company_id=%s ORDER BY b.created_at DESC,b.id LIMIT 50 OFFSET %s
        """, (company, offset)).fetchall()


@router.post("", status_code=201)
def create_batch(company: str):
    require_job_submission(company)
    with database() as connection:
        return connection.execute("""
            INSERT INTO tbox_document_batches(company_id,id) VALUES (%s,%s) RETURNING id
        """, (company, uuid4())).fetchone()


@router.get("/{batch_id}")
def batch_detail(company: str, batch_id: UUID):
    with database() as connection:
        revision = company_revision(connection, company)
        batch = find_batch(connection, company, batch_id)
        return detail(connection, company, batch, revision)


def candidate_rows(connection, company, batch_id):
    return connection.execute("""
        SELECT id,kind,label,definition,structure,evidence,similar_iris,status,version,merged_id,merged_iri,
               decided_by AS "decidedBy",decided_at AS "decidedAt"
        FROM tbox_document_candidates
        WHERE (company_id,batch_id)=(%s,%s)
        ORDER BY CASE kind WHEN 'class' THEN 0 WHEN 'relation' THEN 1 ELSE 2 END,label,id
    """, (company, batch_id)).fetchall()


def detail(connection, company, batch, revision):
    rows = candidate_rows(connection, company, batch["id"])
    official = read_terms(connection, company) if rows else []
    classes = {str(row["id"]): row["label"] for row in rows if row["kind"] == "class"}
    classes.update({term["id"]: term["label"] for term in official if term["kind"] == "class"})
    class_mapping = merged_classes(rows)
    return {
        "id": batch["id"], "status": batch["status"], "createdAt": batch["created_at"],
        "tboxRevision": batch["tbox_revision"], "currentRevision": revision, "error": batch["error"],
        "selectedJobs": batch["selected_jobs"], "files": batch_files(connection, company, batch["job_ids"]),
        "classNames": classes,
        "candidates": [candidate_view(row, official, class_mapping) for row in rows],
    }


def merged_classes(rows):
    return {str(row["id"]): str(row["merged_id"]) for row in rows
            if row["kind"] == "class" and row["status"] == "merged"}


def effective_structure(row, class_mapping):
    return {key: class_mapping.get(value, value) if key in CLASS_REFS else value
            for key, value in row["structure"].items()}


def term_structure(term):
    return {key: term[key] for key in STRUCTURE_FIELDS if term[key] is not None}


def name_conflicts(row, structure, official):
    scope = {key: value for key, value in structure.items() if key in CLASS_REFS}
    name = label_key(row["label"])
    return [term for term in official if term["kind"] == row["kind"]
            and (label_key(term["label"]) == name or
                 (term["kind"] == "class" and any(label_key(alias) == name for alias in term["aliases"])))
            and (not term_structure(term) or all(term[key] == value for key, value in scope.items()))]


def comparable_terms(row, structure, official, conflicts):
    suggested = set(row["similar_iris"]) | {term["iri"] for term in conflicts}
    return [{**term, "structure": term_structure(term), "mergeable": term_structure(term) == structure}
            for term in official if term["kind"] == row["kind"] and term["iri"] in suggested]


def candidate_view(row, official, class_mapping):
    structure = effective_structure(row, class_mapping)
    pending = row["status"] == "pending"
    similar = comparable_terms(row, structure, official, name_conflicts(row, structure, official)) if pending else []
    target = next((term for term in official if term["iri"] == row["merged_iri"]), None)
    return {
        **{key: row[key] for key in ("id", "kind", "label", "definition", "evidence", "status",
                                     "version", "decidedBy", "decidedAt")},
        "iri": term_iri(row["id"]), "structure": structure, "similar": similar,
        "mergedIri": row["merged_iri"], "mergedLabel": target["label"] if target else None,
    }


class Review(BaseModel):
    action: Literal["save", "approve", "merge", "reject"]
    version: int = Field(ge=1)
    definition: str | None = Field(default=None, max_length=MAX_TERM_DEFINITION)
    targetIri: str | None = Field(default=None, max_length=800)
    currentRevision: int | None = Field(default=None, ge=1)


@router.patch("/{batch_id}/candidates/{candidate_id}")
def review(company: str, batch_id: UUID, candidate_id: UUID, command: Review, user=Depends(current_user)):
    with database() as connection:
        revision = company_revision(connection, company, exclusive=True)
        batch = find_batch(connection, company, batch_id)
        rows = candidate_rows(connection, company, batch_id)
        row = next((item for item in rows if item["id"] == candidate_id), None)
        if row is None:
            raise HTTPException(404, "TBox 候选不存在")
        status = {"save": "pending", "approve": "approved", "merge": "merged", "reject": "rejected"}[command.action]
        if row["status"] != "pending":
            if row["status"] == status and (status != "merged" or row["merged_iri"] == command.targetIri):
                return detail(connection, company, batch, revision)
            raise HTTPException(409, "候选已由其他审核处理，请刷新后核对")
        if command.version != row["version"]:
            raise HTTPException(409, "候选定义已更新，请刷新后核对")
        definition = row["definition"] if command.definition is None or status == "rejected" else command.definition.strip()
        if not definition:
            raise HTTPException(422, "请填写业务定义")
        target = None
        if status in {"approved", "merged"}:
            official = read_terms(connection, company)
            by_id = {term["id"]: term for term in official}
            structure = effective_structure(row, merged_classes(rows))
            for key, id_ in structure.items():
                if key in CLASS_REFS and by_id.get(id_, {}).get("kind") != "class":
                    missing = next((item for item in rows if str(item["id"]) == id_), None)
                    if missing and missing["status"] == "pending":
                        raise HTTPException(409, f"请先确认或合并类「{missing['label']}」")
                    if missing and missing["status"] == "rejected":
                        raise HTTPException(409, f"引用的类「{missing['label']}」已驳回")
                    raise HTTPException(409, "引用的正式类已不存在，请核对 TBox 后重新提取")
            conflicts = name_conflicts(row, structure, official)
            if status == "merged":
                if command.currentRevision != revision:
                    raise HTTPException(409, "正式 TBox 已更新，请重新查看相似项")
                target = next((term for term in comparable_terms(row, structure, official, conflicts)
                               if term["iri"] == command.targetIri), None)
                if not target or not target["mergeable"]:
                    raise HTTPException(409, "相似词条已移除或结构不一致，暂不能合并")
                if row["kind"] == "class":
                    if any(term["id"] != target["id"] for term in conflicts):
                        raise HTTPException(409, "该名称已属于另一个正式类，请先在 TBox 核对")
                    if label_key(row["label"]) not in {label_key(name) for name in target["aliases"]}:
                        connection.execute("""
                            UPDATE tbox_terms SET aliases=array_append(aliases,%s)
                            WHERE (company_id,id)=(%s,%s)
                        """, (row["label"], company, target["id"]))
                        revision = advance_revision(connection, company)["tbox_revision"]
            else:
                iri = term_iri(candidate_id)
                if conflicts or str(candidate_id) in by_id or any(term["iri"] == iri for term in official):
                    raise HTTPException(409, "已存在同名或同 IRI 的正式词条，请核对相似项")
                fields = [structure.get(field) for field in STRUCTURE_FIELDS]
                revision = write_term(connection, company, candidate_id, row["kind"], row["label"],
                                      iri, definition, fields)["tbox_revision"]
        connection.execute("""
            UPDATE tbox_document_candidates
            SET definition=%s,status=%s,version=version+1,merged_id=%s,merged_iri=%s,
                decided_by=%s,decided_at=CASE WHEN %s='pending' THEN NULL ELSE now() END
            WHERE (company_id,batch_id,id)=(%s,%s,%s)
        """, (definition, status, target["id"] if target else None, target["iri"] if target else None,
               user["username"] if status != "pending" else None, status, company, batch_id, candidate_id))
        return detail(connection, company, batch, revision)


@router.post("/{batch_id}/files", status_code=202)
def upload_file(company: str, batch_id: UUID, file: UploadFile):
    require_job_submission(company)
    filename, content = read_upload(file)
    if not content.startswith(b"%PDF-"):
        raise HTTPException(422, "请上传 PDF")
    with database() as connection:
        revision = company_revision(connection, company)
        batch = find_batch(connection, company, batch_id, edit=True)
        if batch["status"] != "draft":
            raise HTTPException(409, "只能为待提交批次添加资料")
        job = queue_parse_job(connection, company, filename, content, revision, [], "tbox")
        if job["id"] not in batch["job_ids"]:
            if len(batch["job_ids"]) >= MAX_FILES:
                raise HTTPException(422, f"每个批次最多 {MAX_FILES} 份资料")
            connection.execute("""
                UPDATE tbox_document_batches SET job_ids=array_append(job_ids,%s)
                WHERE (company_id,id)=(%s,%s)
            """, (job["id"], company, batch_id))
        return job


@router.post("/{batch_id}/files/{job_id}/retry", status_code=202)
def retry_file(company: str, batch_id: UUID, job_id: UUID):
    require_job_submission(company)
    with database() as connection:
        batch = find_batch(connection, company, batch_id)
        if job_id not in batch["job_ids"]:
            raise HTTPException(404, "批次资料不存在")
        return retry_parse_job(connection, company, job_id, "tbox")


class Selection(BaseModel):
    jobIds: list[UUID] = Field(min_length=1, max_length=MAX_FILES)


@router.post("/{batch_id}/extract", status_code=202)
def queue_batch(company: str, batch_id: UUID, selection: Selection):
    require_job_submission(company)
    with database() as connection:
        revision = company_revision(connection, company)
        batch = find_batch(connection, company, batch_id, edit=True)
        ids = set(selection.jobIds)
        if batch["status"] in {"queued", "running", "succeeded"} and ids == set(batch["selected_jobs"]):
            return {"id": batch_id, "status": batch["status"]}
        if batch["status"] not in {"draft", "failed"}:
            raise HTTPException(409, "批次已提交")
        if not ids.issubset(batch["job_ids"]):
            raise HTTPException(422, "请选择本批次的资料")
        selected = [id_ for id_ in batch["job_ids"] if id_ in ids]
        if batch["status"] == "failed":
            if selected != batch["selected_jobs"]:
                raise HTTPException(409, "重试须使用原批次选择的资料")
            connection.execute("""
                UPDATE tbox_document_batches SET status='queued',error=NULL,started_at=NULL
                WHERE (company_id,id)=(%s,%s)
            """, (company, batch_id))
        else:
            files = batch_files(connection, company, selected)
            if len(files) != len(selected) or any(file["status"] != "succeeded" for file in files):
                raise HTTPException(422, "只能提取已解析成功的资料")
            connection.execute("""
                UPDATE tbox_document_batches SET status='queued',selected_jobs=%s,tbox_revision=%s,terms=%s
                WHERE (company_id,id)=(%s,%s)
            """, (selected, revision, Jsonb(read_terms(connection, company)), company, batch_id))
        return {"id": batch_id, "status": "queued"}


class ExpiredBatch(Exception):
    pass


def run_batch_once(lease_seconds, model_factory=TrustGraph):
    with database() as connection:
        connection.execute("""
            UPDATE tbox_document_batches SET status='failed',error='TBox 提取超时，可重试'
            WHERE status='running' AND started_at<=now() - %s * interval '1 second'
        """, (lease_seconds,))
        batch = connection.execute("""
            UPDATE tbox_document_batches SET status='running',attempt=attempt+1,started_at=now()
            WHERE (company_id,id)=(
                SELECT company_id,id FROM tbox_document_batches WHERE status='queued'
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            ) RETURNING *
        """).fetchone()
    if not batch:
        return False
    company, batch_id = batch["company_id"], batch["id"]
    scope = (company, batch_id, batch["attempt"], lease_seconds)

    def keep_lease():
        with database() as connection:
            row = connection.execute("""
                UPDATE tbox_document_batches SET started_at=now()
                WHERE (company_id,id,attempt)=(%s,%s,%s)
                    AND status='running' AND started_at>now() - %s * interval '1 second'
                RETURNING id
            """, scope).fetchone()
            if row is None:
                raise ExpiredBatch

    try:
        with database() as connection:
            files = batch_files(connection, company, batch["selected_jobs"], with_pages=True)
        if len(files) != len(batch["selected_jobs"]):
            raise ValueError("缺少批次资料")
        documents = [{"id": str(file["id"]), "filename": file["filename"],
                      "pages": ParsedDocument.model_validate(file["result"]).evidence_pages()} for file in files]
        candidates = extract_batch(model_factory(company), batch["terms"], documents, keep_lease)
        error = None
    except ExpiredBatch:
        return True
    except (TrustGraphError, ValueError, KeyError, TypeError):
        log.warning("企业 TBox 批次提取失败: %s", batch_id)
        candidates = []
        error = "TBox 提取未完成，可重试"

    with database() as connection:
        active = connection.execute("""
            UPDATE tbox_document_batches SET status=%s,error=%s,started_at=NULL
            WHERE (company_id,id,attempt)=(%s,%s,%s)
                AND status='running' AND started_at>now() - %s * interval '1 second'
            RETURNING id
        """, ("failed" if error else "succeeded", error, *scope)).fetchone()
        if active and candidates:
            with connection.cursor() as cursor:
                cursor.executemany("""
                    INSERT INTO tbox_document_candidates(company_id,batch_id,id,kind,label,definition,
                        structure,evidence,similar_iris)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """, [(company, batch_id, item["id"], item["kind"], item["label"], item["definition"],
                       Jsonb(item["structure"]), Jsonb(item["evidence"]), item["similarIris"]) for item in candidates])
    return True
