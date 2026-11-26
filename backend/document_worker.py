import base64
import json
import logging
import time

import psycopg
from fastapi import HTTPException
from psycopg.types.json import Jsonb

from auth import database
from document_jobs import ParsedDocument, add_candidates, save_document
from document_search import persist_chunks, run_index_once
from graph_index import run_graph_index_once
from main import extract_candidates
from tbox_documents import run_batch_once
from trustgraph_client import TrustGraph, TrustGraphError

PARSE_FLOW = "ontology-docling-parse"
PARSE_COLLECTION = "ontology-docling-staging"
PARSE_TIMEOUT = 120
JOB_LEASE = 300
log = logging.getLogger(__name__)


class JobFailure(Exception):
    pass


def submit_pdf(api, source, filename, content):
    meta = {"id": source, "kind": "application/pdf", "title": filename, "time": int(time.time()),
            "comments": "", "tags": ["ontology-docling-job"]}
    chunk_size = 1024 * 1024
    if len(content) <= chunk_size:
        api.library("add-document", **{"document-metadata": meta, "content": base64.b64encode(content).decode()})
        return
    session = api.library("begin-upload", **{
        "document-metadata": meta, "total-size": len(content), "chunk-size": chunk_size,
    })
    upload_id = session["upload-id"]
    chunk_size = session["chunk-size"]
    try:
        for index, offset in enumerate(range(0, len(content), chunk_size)):
            api.library("upload-chunk", **{
                "upload-id": upload_id, "chunk-index": index,
                "content": base64.b64encode(content[offset:offset + chunk_size]).decode(),
            })
        api.library("complete-upload", **{"upload-id": upload_id})
    except TrustGraphError:
        try:
            api.library("abort-upload", **{"upload-id": upload_id})
        except TrustGraphError:
            log.warning("Librarian 未确认终止上传")
        raise


def parse_pdf(api, job):
    if api.flow == PARSE_FLOW or api.collection == PARSE_COLLECTION:
        raise JobFailure("正式查询的 Flow 或 Collection 与解析配置冲突")
    source = f"urn:doc:yunhe:p01:{job['id']}:{job['attempt']}"
    submit_pdf(api, source, job["filename"], job["content"])
    api.library("add-processing", **{"processing-metadata": {
        "id": source, "document-id": source, "time": int(time.time()),
        "flow": PARSE_FLOW, "collection": PARSE_COLLECTION, "tags": ["ontology-docling-job"],
    }})
    deadline = time.monotonic() + PARSE_TIMEOUT
    while time.monotonic() < deadline:
        response = api.library("get-document-content", missing_ok=True, **{"document-id": source + ":result"})
        if response is not None:
            manifest = json.loads(base64.b64decode(response["content"], validate=True))
            if not isinstance(manifest, dict) or manifest.get("source") != source:
                raise JobFailure("解析结果与当前任务尝试不匹配")
            # 清理由收到结果的任务完成。超时后保留记录，避免关闭在途请求。
            try:
                api.library("remove-processing", **{"processing-id": source})
            except TrustGraphError:
                log.warning("Librarian 未确认清理已完成的任务 %s", job["id"])
            if manifest.get("status") == "failed":
                raise JobFailure("Docling 无法完整解析该 PDF，请检查文件、页数或文本量")
            return ParsedDocument.model_validate(manifest)
        time.sleep(2)
    raise JobFailure("等待 Docling 完成结果超时，可重试")


def claim():
    with database() as connection:
        connection.execute("""
            UPDATE document_jobs SET status='failed',error='任务执行超时，可重试',finished_at=now()
            WHERE status='running' AND started_at <= now() - %s * interval '1 second'
        """, (JOB_LEASE,))
        return connection.execute("""
            UPDATE document_jobs SET status='running',started_at=now()
            WHERE (company_id,id) = (
                SELECT company_id,id FROM document_jobs WHERE status='queued'
                ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
            )
            RETURNING *
        """).fetchone()


def finish(job, *, parsed=None, error=None):
    scope = (job["company_id"], job["id"], job["attempt"])
    with database() as connection:
        running = connection.execute("""
            SELECT 1 FROM document_jobs WHERE company_id=%s AND id=%s AND attempt=%s AND status='running'
              AND started_at > now() - %s * interval '1 second'
            FOR UPDATE
        """, (*scope, JOB_LEASE)).fetchone()
        if not running:
            return
        if error:
            connection.execute("""
                UPDATE document_jobs SET status='failed',error=%s,finished_at=now()
                WHERE company_id=%s AND id=%s AND attempt=%s
            """, (error, *scope))
            return
        document, created = save_document(connection, job["company_id"], job["filename"], job["sha256"],
                                          job["content"], job["tbox_revision"])
        result = parsed.model_dump()
        if job["purpose"] == "abox":
            persist_chunks(connection, job["company_id"], document, parsed.pages)
            prior = connection.execute("SELECT 1 FROM abox_facts WHERE company_id=%s AND document_id=%s LIMIT 1",
                                       (job["company_id"], document)).fetchone()
            result.update(candidateCount=0, existingDocument=not created,
                          extractionStatus="succeeded" if prior else "queued")
        connection.execute("""
            UPDATE document_jobs SET status='succeeded',document_id=%s,result=%s,content=NULL,finished_at=now()
            WHERE company_id=%s AND id=%s AND attempt=%s
        """, (document, Jsonb(result), *scope))


def run_once():
    job = claim()
    if not job:
        return False
    try:
        api = TrustGraph(job["company_id"])
        parsed = parse_pdf(api, job)
    except (JobFailure, TrustGraphError) as exc:
        finish(job, error=str(exc))
    except (ValueError, KeyError, TypeError):
        finish(job, error="解析结果格式无效，可重试")
    else:
        finish(job, parsed=parsed)
    return True


def run_extraction_once():
    with database() as connection:
        connection.execute("""
            UPDATE document_jobs SET result=result || '{"extractionStatus":"failed","extractionError":"抽取超时，可重试"}',
                extraction_started_at=NULL
            WHERE purpose='abox' AND result->>'extractionStatus'='running'
                AND extraction_started_at <= now() - %s * interval '1 second'
        """, (JOB_LEASE,))
        job = connection.execute("""
            UPDATE document_jobs SET extraction_started_at=now(),result=result || '{"extractionStatus":"running"}'
            WHERE (company_id,id)=(
                SELECT company_id,id FROM document_jobs
                WHERE purpose='abox' AND status='succeeded' AND result->>'extractionStatus'='queued'
                ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED
            ) RETURNING *
        """).fetchone()
    if not job:
        return False
    error = None
    candidates = []
    status = "succeeded"
    try:
        api = TrustGraph(job["company_id"])
        parsed = ParsedDocument.model_validate(job["result"])
        candidates = extract_candidates(api, job["terms"], parsed.evidence_pages())
    except HTTPException as exc:
        error = str(exc.detail)
        status = "empty" if error == "未找到与当前 TBox 匹配且有原文依据的事实" else "failed"
    except (TrustGraphError, ValueError, KeyError, TypeError):
        status = "failed"
        error = "本体抽取未完成，可重试"
    with database() as connection:
        scope = (job["company_id"], job["id"], job["extraction_started_at"])
        active = connection.execute("""
            SELECT 1 FROM document_jobs WHERE (company_id,id,extraction_started_at)=(%s,%s,%s)
              AND result->>'extractionStatus'='running'
              AND extraction_started_at>now() - %s * interval '1 second' FOR UPDATE
        """, (*scope, JOB_LEASE)).fetchone()
        if not active:
            return True
        source = (job["company_id"], job["document_id"])
        connection.execute("SELECT 1 FROM source_documents WHERE (company_id,id)=(%s,%s) FOR UPDATE", source)
        prior = connection.execute("SELECT 1 FROM abox_facts WHERE (company_id,document_id)=(%s,%s) LIMIT 1",
                                   source).fetchone()
        if prior:
            status, candidates, error = "succeeded", [], None
        elif candidates:
            add_candidates(connection, *source, candidates)
        connection.execute("""
            UPDATE document_jobs SET result=result || %s,extraction_started_at=NULL
            WHERE (company_id,id,extraction_started_at)=(%s,%s,%s)
        """, (Jsonb({"extractionStatus": status, "extractionError": error, "candidateCount": len(candidates)}), *scope))
    return True


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            parsed = run_once()
            extracted = run_extraction_once()
            tbox_extracted = run_batch_once(JOB_LEASE)
            indexed = run_index_once(parse_pdf)
            graphed = run_graph_index_once()
            if parsed or extracted or tbox_extracted or indexed or graphed:
                continue
        except psycopg.Error:
            log.exception("数据库任务处理失败")
        time.sleep(2)
