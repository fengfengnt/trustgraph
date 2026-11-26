from hashlib import sha256
from io import BytesIO
import os
from typing import Literal
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, UploadFile
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from auth import database, require_company
from tbox_terms import read_abox_terms

MAX_PDF_BYTES = 8 * 1024 * 1024
MAX_PAGES = 8
MAX_TEXT = 24000
JOB_FIELDS = """id,filename,status,attempt,tbox_revision AS "tboxRevision",document_id AS "documentId",
               created_at AS "createdAt",started_at AS "startedAt",finished_at AS "finishedAt",error"""
router = APIRouter(prefix="/api/companies/{company}/document-jobs", dependencies=[Depends(require_company)])


def document_jobs_enabled(company):
    return company in os.getenv("DOCUMENT_JOBS_COMPANIES", "").split()


def require_job_submission(company):
    if not document_jobs_enabled(company):
        raise HTTPException(503, "当前企业暂停提交和重试处理任务")


class ParsedChunk(BaseModel):
    id: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=MAX_TEXT)


class ParsedPage(BaseModel):
    page: int = Field(ge=1, le=MAX_PAGES)
    id: str = Field(min_length=1, max_length=160)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    chunks: list[ParsedChunk] = Field(min_length=1, max_length=32)
    tables: list[list[list[str]]]


class ParsedDocument(BaseModel):
    status: Literal["succeeded"]
    page_count: int = Field(ge=1, le=MAX_PAGES)
    pages: list[ParsedPage] = Field(min_length=1, max_length=MAX_PAGES)

    @model_validator(mode="after")
    def check_pages(self):
        numbers = [page.page for page in self.pages]
        ids = [page.id for page in self.pages] + [chunk.id for page in self.pages for chunk in page.chunks]
        if (numbers != sorted(set(numbers)) or numbers[-1] > self.page_count
                or len(set(ids)) != len(ids)
                or sum(map(len, self.evidence_pages())) > MAX_TEXT):
            raise ValueError("解析结果的标识、页码或文本量不符")
        return self

    def evidence_pages(self):
        by_number = {page.page: " ".join(page.text.split()) for page in self.pages}
        return [by_number.get(number, "") for number in range(1, self.page_count + 1)]


def read_upload(file):
    content = file.file.read(MAX_PDF_BYTES + 1)
    if len(content) > MAX_PDF_BYTES:
        raise HTTPException(413, "PDF 文件大小上限为 8 MB")
    filename = (file.filename or "source.pdf").replace("\\", "/").rsplit("/", 1)[-1][:180]
    return filename, content


def save_document(connection, company, filename, digest, content, revision):
    doc_id = uuid4()
    inserted = connection.execute("""
        INSERT INTO source_documents(company_id,id,filename,sha256,content,tbox_revision)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (company_id,sha256,tbox_revision) DO NOTHING RETURNING id
    """, (company, doc_id, filename, digest, content, revision)).fetchone()
    if not inserted:
        existing = connection.execute("""
            SELECT id FROM source_documents WHERE company_id=%s AND sha256=%s AND tbox_revision=%s
        """, (company, digest, revision)).fetchone()
        return existing["id"], False
    return doc_id, True


def add_candidates(connection, company, doc_id, candidates):
    with connection.cursor() as cursor:
        cursor.executemany("""
            INSERT INTO abox_facts(company_id,id,document_id,subject,subject_type,predicate,predicate_iri,
                predicate_kind,object,page,excerpt)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, [(company, uuid4(), doc_id, *candidate) for candidate in candidates])


def save_pending(connection, company, filename, digest, content, revision, candidates):
    doc_id, created = save_document(connection, company, filename, digest, content, revision)
    if not created:
        scope = (company, doc_id)
        connection.execute("SELECT 1 FROM source_documents WHERE (company_id,id)=(%s,%s) FOR UPDATE", scope)
        if connection.execute("SELECT 1 FROM abox_facts WHERE (company_id,document_id)=(%s,%s) LIMIT 1", scope).fetchone():
            return doc_id, False
    add_candidates(connection, company, doc_id, candidates)
    return doc_id, True


@router.post("", status_code=202)
def queue_document(company: str, file: UploadFile):
    require_job_submission(company)
    filename, content = read_upload(file)
    if not content.startswith(b"%PDF-"):
        raise HTTPException(422, "请上传 PDF")
    with database() as connection:
        revision = connection.execute("""
            SELECT tbox_revision FROM companies WHERE id=%s FOR SHARE
        """, (company,)).fetchone()["tbox_revision"]
        return queue_parse_job(connection, company, filename, content, revision, read_abox_terms(connection, company), "abox")


def queue_parse_job(connection, company, filename, content, revision, terms, purpose):
    digest = sha256(content).hexdigest()
    job = connection.execute(f"""
        INSERT INTO document_jobs(company_id,id,filename,sha256,content,tbox_revision,terms,purpose)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (company_id,sha256,tbox_revision,purpose) DO NOTHING
        RETURNING {JOB_FIELDS}
    """, (company, uuid4(), filename, digest, content, revision, Jsonb(terms), purpose)).fetchone()
    return job or connection.execute(f"""
        SELECT {JOB_FIELDS} FROM document_jobs
        WHERE company_id=%s AND sha256=%s AND tbox_revision=%s AND purpose=%s
    """, (company, digest, revision, purpose)).fetchone()


@router.get("")
def list_jobs(company: str, offset: int = 0):
    if offset < 0:
        raise HTTPException(422, "无效的分页位置")
    with database() as connection:
        return connection.execute(f"""
            SELECT {JOB_FIELDS} FROM document_jobs WHERE company_id=%s AND purpose='abox'
            ORDER BY created_at DESC,id LIMIT 50 OFFSET %s
        """, (company, offset)).fetchall()


@router.get("/{job_id}")
def job_detail(company: str, job_id: UUID):
    with database() as connection:
        row = connection.execute(f"""
            SELECT {JOB_FIELDS},result FROM document_jobs WHERE company_id=%s AND id=%s AND purpose='abox'
        """, (company, job_id)).fetchone()
    if not row:
        raise HTTPException(404, "处理任务不存在")
    return row


@router.get("/{job_id}/source")
def preview_source(company: str, job_id: UUID):
    with database() as connection:
        row = connection.execute("""
            SELECT j.filename, coalesce(j.content, d.content) AS content
            FROM document_jobs j LEFT JOIN source_documents d
                ON (d.company_id,d.id)=(j.company_id,j.document_id)
            WHERE j.company_id=%s AND j.id=%s AND j.purpose='abox'
        """, (company, job_id)).fetchone()
    if not row:
        raise HTTPException(404, "处理任务不存在")
    content = row["content"]
    try:
        if not content or len(content) > MAX_PDF_BYTES:
            raise ValueError("Missing or oversized original PDF")
        reader = PdfReader(BytesIO(content))
        if reader.is_encrypted:
            raise HTTPException(422, {"code": "pdf_locked", "message": "PDF 已加密，无法在线预览。"})
        node = reader.root_object["/Pages"]
        for _ in range(32):
            if node.get("/Type") == "/Page":
                break
            node = node["/Kids"][0].get_object()
        else:
            raise ValueError("PDF page tree too deep")
    except (PyPdfError, ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError) as error:
        raise HTTPException(422, {"code": "pdf_unreadable", "message": "PDF 损坏或结构不完整，无法预览。"}) from error
    return Response(content, media_type="application/pdf", headers={
        "Cache-Control": "private, no-store",
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(row['filename'], safe='')}",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/{job_id}/retry", status_code=202)
def retry_job(company: str, job_id: UUID):
    require_job_submission(company)
    with database() as connection:
        return retry_parse_job(connection, company, job_id, "abox")


def retry_parse_job(connection, company, job_id, purpose):
    row = connection.execute(f"""
        UPDATE document_jobs SET status='queued',attempt=attempt+1,started_at=NULL,finished_at=NULL,error=NULL
        WHERE company_id=%s AND id=%s AND purpose=%s AND status='failed'
        RETURNING {JOB_FIELDS}
    """, (company, job_id, purpose)).fetchone()
    if row:
        return row
    existing = connection.execute(
        "SELECT 1 FROM document_jobs WHERE company_id=%s AND id=%s AND purpose=%s", (company, job_id, purpose)
    ).fetchone()
    if not existing:
        raise HTTPException(404, "处理任务不存在")
    raise HTTPException(409, "仅失败任务可重试")


@router.post("/{job_id}/retry-extraction", status_code=202)
def retry_extraction(company: str, job_id: UUID):
    require_job_submission(company)
    with database() as connection:
        row = connection.execute(f"""
            UPDATE document_jobs SET result=jsonb_set(result,'{{extractionStatus}}','"queued"'),
                extraction_started_at=NULL
            WHERE company_id=%s AND id=%s AND purpose='abox' AND status='succeeded'
              AND result->>'extractionStatus' IN ('failed','empty')
            RETURNING {JOB_FIELDS},result
        """, (company, job_id)).fetchone()
        if row:
            return row
        existing = connection.execute("SELECT 1 FROM document_jobs WHERE company_id=%s AND id=%s AND purpose='abox'",
                                      (company, job_id)).fetchone()
        if not existing:
            raise HTTPException(404, "处理任务不存在")
        raise HTTPException(409, "当前抽取状态无法重试")
