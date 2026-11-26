import os
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from auth import current_user, database, require_company
from trustgraph_client import TrustGraph, TrustGraphError

COLLECTION = "ontology-document-search"
FLOW = "ontology-document-index"
LEASE_SECONDS = 300
log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/companies/{company}", dependencies=[Depends(require_company)])


def document_search_enabled(company):
    return company in os.getenv("DOCUMENT_SEARCH_COMPANIES", "").split()


def persist_chunks(connection, company, doc_id, pages):
    items = [(company, doc_id, page.page, position,
              uuid5(NAMESPACE_URL, f"yunhe:chunk:{company}:{doc_id}:{page.page}:{position}"), chunk.text)
             for page in pages for position, chunk in enumerate(page.chunks, start=1)]
    if items:
        with connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO document_chunks(company_id,document_id,page,position,id,text)
                VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (company_id,document_id,page,position) DO NOTHING
            """, items)


@router.get("/document-search/catalog")
def catalog(company: str, offset: int = Query(0, ge=0)):
    with database() as connection:
        rows = connection.execute("""
            SELECT d.id,d.filename,coalesce(s.status,'private') AS status,s.error
            FROM source_documents d LEFT JOIN document_search_state s
                ON (s.company_id,s.document_id)=(d.company_id,d.id)
            WHERE d.company_id=%s ORDER BY d.created_at DESC,d.id LIMIT 50 OFFSET %s
        """, (company, offset)).fetchall()
    return {"enabled": document_search_enabled(company), "items": rows}


class Visibility(BaseModel):
    enabled: bool


@router.post("/documents/{document_id}/searchability")
def authorize(company: str, document_id: UUID, visibility: Visibility, user=Depends(current_user)):
    if visibility.enabled and not document_search_enabled(company):
        raise HTTPException(503, "当前企业未开启原文索引")
    desired = "indexing" if visibility.enabled else "private"
    with database() as connection:
        source = connection.execute("SELECT 1 FROM source_documents WHERE company_id=%s AND id=%s FOR UPDATE",
                                    (company, document_id)).fetchone()
        if not source:
            raise HTTPException(404, "文件不存在")
        current = connection.execute("""
            SELECT status FROM document_search_state WHERE company_id=%s AND document_id=%s
        """, (company, document_id)).fetchone()
        if current and visibility.enabled and current["status"] in {"indexing","searchable"}:
            return current
        row = connection.execute("""
            INSERT INTO document_search_state(company_id,document_id,status,authorized_by)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (company_id,document_id) DO UPDATE SET status=excluded.status,
                authorized_by=excluded.authorized_by, generation=document_search_state.generation+1,
                error=NULL,claimed_at=NULL,updated_at=now()
            RETURNING status
        """, (company, document_id, desired, user["username"])).fetchone()
    return row


def collect_hits(company, candidates):
    ids = {}
    for item in candidates:
        chunk = item.get("chunk_id", "")
        publication = item.get("attributes", {}).get("publication")
        if not isinstance(chunk, str) or not chunk.startswith("urn:yunhe:chunk:") or not isinstance(publication, str):
            continue
        try:
            ident, generation = chunk.removeprefix("urn:yunhe:chunk:").split(":")
            document, active_generation = publication.split(":")
            if generation == active_generation:
                ids[UUID(ident)] = (UUID(document), int(generation))
        except ValueError:
            continue
    if not ids:
        return []
    with database() as connection:
        rows = connection.execute("""
            SELECT c.id AS "chunkId",c.document_id AS "documentId",c.page,c.text,d.filename AS file,s.generation
            FROM document_chunks c
            JOIN document_search_state s ON (s.company_id,s.document_id)=(c.company_id,c.document_id)
            JOIN source_documents d ON (d.company_id,d.id)=(c.company_id,c.document_id)
            WHERE c.company_id=%s AND s.status='searchable' AND c.indexed_generation=s.generation AND c.id=ANY(%s)
        """, (company, list(ids))).fetchall()
    by_id = {row["chunkId"]: row for row in rows if ids[row["chunkId"]] == (row["documentId"],row.pop("generation"))}
    return [by_id[ident] for ident in ids if ident in by_id]


@router.get("/document-search")
def search(company: str, q: str = Query(..., min_length=1, max_length=300), offset: int = Query(0, ge=0, le=80)):
    if not document_search_enabled(company):
        raise HTTPException(503, "当前企业未开启原文检索")
    query = q.strip()
    if not query:
        raise HTTPException(422, "请输入原文检索词")
    api = TrustGraph(company)
    if api.collection == COLLECTION:
        raise HTTPException(503, "原文集合和正式集合配置冲突")
    api.flow = FLOW
    with database() as connection:
        published = connection.execute("""
            SELECT document_id,generation FROM document_search_state WHERE company_id=%s AND status='searchable'
        """, (company,)).fetchall()
    if not published:
        return {"items": [], "nextOffset": None}
    vector = api.embed([query])[0]

    def lookup(row):
        publication = f"{row['document_id']}:{row['generation']}"
        result = api._post(f"/api/v1/flow/{FLOW}/service/document-embeddings",
                           {"collection": COLLECTION, "vector": vector, "limit": offset + 21,
                            "attributes": {"publication": publication}}, "原文向量检索", timeout=15)
        return [hit for hit in result.get("chunks", [])
                if hit.get("attributes", {}).get("publication") == publication]

    # The Qdrant adapter combines attributes with AND. Query each active publication separately.
    with ThreadPoolExecutor(max_workers=6) as executor:
        candidates = [hit for matches in executor.map(lookup, published) for hit in matches]
    candidates.sort(key=lambda hit: (-float(hit.get("score", 0)), hit.get("chunk_id", "")))
    rows = collect_hits(company, candidates)
    items = []
    for row in rows[offset:offset + 20]:
        text = row.pop("text")
        match = text.lower().find(query.lower())
        start = max(0, match - 80)
        items.append({**row, "excerpt": text[start:start + 450]})
    return {"items": items, "nextOffset": offset + 20 if len(rows) > offset + 20 else None}


def run_index_once(parse_pdf):
    companies = os.getenv("DOCUMENT_SEARCH_COMPANIES", "").split()
    if not companies:
        return False
    with database() as connection:
        connection.execute("""
            UPDATE document_search_state SET status='index_failed',error='索引任务超时，可重试',claimed_at=NULL
            WHERE status='indexing' AND claimed_at <= now() - %s * interval '1 second'
        """, (LEASE_SECONDS,))
        job = connection.execute("""
            UPDATE document_search_state SET claimed_at=now() WHERE (company_id,document_id)=(
                SELECT company_id,document_id FROM document_search_state
                WHERE company_id=ANY(%s) AND status='indexing' AND claimed_at IS NULL
                ORDER BY updated_at,document_id LIMIT 1 FOR UPDATE SKIP LOCKED
            ) RETURNING *
        """, (companies,)).fetchone()
    if not job:
        return False
    scope = (job["company_id"], job["document_id"])
    generation = job["generation"]
    try:
        api = TrustGraph(scope[0])
        if api.collection == COLLECTION or COLLECTION not in api.collection_names():
            raise TrustGraphError("企业原文检索集合未就绪")
        with database() as connection:
            chunks = connection.execute("""
                SELECT id,text FROM document_chunks WHERE company_id=%s AND document_id=%s ORDER BY page,position
            """, scope).fetchall()
            original = None if chunks else connection.execute("""
                SELECT filename,content FROM source_documents WHERE company_id=%s AND id=%s
            """, scope).fetchone()
        if original is not None:
            parsed = parse_pdf(api, {**original, "id": uuid5(NAMESPACE_URL, f"yunhe:history:{scope[0]}:{scope[1]}"),
                                     "attempt": generation})
            with database() as connection:
                persist_chunks(connection, *scope, parsed.pages)
                chunks = connection.execute("""
                    SELECT id,text FROM document_chunks WHERE company_id=%s AND document_id=%s ORDER BY page,position
                """, scope).fetchall()
        if not chunks:
            raise ValueError("未获得可检索文本")
        api.flow = FLOW
        vectors = api.embed([chunk["text"] for chunk in chunks])
        items = [{"chunk_id": f"urn:yunhe:chunk:{chunk['id']}:{generation}", "vector": vector,
                  "attributes": {"publication": f"{scope[1]}:{generation}"}}
                 for chunk, vector in zip(chunks, vectors)]
        api.import_rows("document-embeddings", [{"metadata": {"id": f"urn:uuid:{scope[1]}", "collection": COLLECTION},
                                                 "chunks": items}])
        for _ in range(12):
            response = api.request("document-embeddings", {
                "vector": vectors[0], "limit": len(items) + 2, "collection": COLLECTION,
                "attributes": {"publication": f"{scope[1]}:{generation}"},
            })
            if {item["chunk_id"] for item in items} <= {item["chunk_id"] for item in response.get("chunks", [])}:
                break
            time.sleep(0.8)
        else:
            raise TrustGraphError("原文向量写入尚未读回")
    except Exception as exc:
        log.warning("Document index %s failed: %s", scope[1], str(exc) if isinstance(exc, TrustGraphError) else type(exc).__name__)
        with database() as connection:
            connection.execute("""
                UPDATE document_search_state SET status='index_failed',error='原文解析或向量索引未就绪，可重试',claimed_at=NULL
                WHERE (company_id,document_id,generation,claimed_at)=(%s,%s,%s,%s) AND status='indexing'
            """, (*scope, generation, job["claimed_at"]))
        return True
    with database() as connection:
        changed = connection.execute("""
            UPDATE document_search_state SET status='searchable',claimed_at=NULL,updated_at=now()
            WHERE (company_id,document_id,generation,claimed_at)=(%s,%s,%s,%s) AND status='indexing'
        """, (*scope, generation, job["claimed_at"])).rowcount
        if changed:
            connection.execute("""
                UPDATE document_chunks SET indexed_generation=%s WHERE company_id=%s AND document_id=%s
            """, (generation, *scope))
    return True
