"""Document and evidence acceptance cases for the reused auto environment."""

from contextlib import nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ContentStream

from .fixtures import MANIFEST, ROOT, extraction_fact
from .runtime import CaseContext, EnvironmentBlocked


SOURCE_FIELDS = ("id", "documentId", "file", "page", "excerpt")
GRAPH_FIELDS = ("subject", "predicate", "object", "excerpt")
PARSE_IN_FLIGHT = {"queued", "running"}
EXTRACTION_END = {"succeeded", "empty", "failed"}
EMPTY_ANSWER = {"answer": "当前已发布的知识不足以回答这个问题。", "sources": []}


def _pdf(role, nonce, *, fixture="primary", marker=None, identifier=None):
    sample = MANIFEST["cases"][f"{role}-{fixture}"]
    original = MANIFEST["roles"][role]["identifier"].encode()
    writer = PdfWriter(clone_from=ROOT / sample["pdf"])
    if marker or identifier:
        for page_number, page in enumerate(writer.pages, 1):
            content = page.get_contents().get_data()
            if marker == "fail":
                content = content.replace(sample["marker"].encode(), f"Ontology task7 auto fail {nonce}".encode())
            if marker == "retry" and page_number == 1:
                content += f"\nBT /F1 10 Tf 56 540 Td (Ontology task7 auto retry {nonce}) Tj ET".encode()
            if identifier:
                content = content.replace(original, identifier.encode())
            stream = ContentStream(None, writer)
            stream.set_data(content)
            page.replace_contents(stream)
    writer.add_metadata({"/Subject": f"Ontology auto acceptance {nonce}"})
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


def _poll(fetch, ready, message):
    deadline = monotonic() + 330
    while True:
        value = fetch()
        if ready(value):
            return value
        if monotonic() >= deadline:
            raise AssertionError(message)
        sleep(1)


@dataclass
class _OwnedPdf:
    filename: str
    content: bytes
    identifier: str
    confirmed_uploads: dict[str, UUID] = field(default_factory=dict)
    pending_upload: str | None = None

    @property
    def prior_result_can_mask_upload(self):
        return self.pending_upload in self.confirmed_uploads or (
            self.pending_upload == "/documents" and "/document-jobs" in self.confirmed_uploads
        )

    @property
    def digest(self):
        return sha256(self.content).hexdigest()

    @property
    def search_token(self):
        return self.filename.removesuffix(".pdf")


class _DocumentCase:
    def __init__(self, ctx: CaseContext, *, mode="fixed"):
        ctx.target.validate("fixed")
        if ctx.base_url != "https://ontology-auto.lvh.me" or ctx.mode != mode or ctx.role not in MANIFEST["roles"]:
            raise EnvironmentBlocked("document scenario requires the exact auto HTTPS role and mode")
        self.ctx = ctx
        self.company = ctx.credentials().company_id
        if not self.company:
            raise EnvironmentBlocked("document scenario requires a company identity")
        self.scenario = MANIFEST["roles"][ctx.role]
        self.graph = ctx.graph(self.company)
        with ctx.database():
            pass
        self.http = ctx.session()
        self.path = f"/api/companies/{quote(self.company, safe='')}"

    def _request(self, method, path="", *, status=200, timeout=45, **kwargs):
        response = self.http.request(method, self.path + path, timeout=timeout, **kwargs)
        if response.status_code in {502, 503, 504}:
            raise EnvironmentBlocked(f"{method} {path} unavailable (HTTP {response.status_code})")
        assert response.status_code == status, f"{method} {path} returned HTTP {response.status_code}, expected {status}"
        return response

    def read(self, path="", **kwargs):
        return self._request("GET", path, **kwargs).json()

    def post(self, path, **kwargs):
        return self._request("POST", path, **kwargs).json()

    def upload(self, pdf, *, path="/document-jobs", status=202, filename=None):
        self._upload_journal(pdf).write_text(json.dumps({
            "companyId": self.company,
            "filename": pdf.filename,
            "sha256": pdf.digest,
            "uploadPath": path,
            "confirmedUploadPaths": sorted(pdf.confirmed_uploads),
        }, indent=2) + "\n", encoding="utf-8")
        pdf.pending_upload = path
        result = self.post(path, status=status, timeout=120, files={
            "file": (filename or pdf.filename, pdf.content, "application/pdf"),
        })
        pdf.confirmed_uploads[path] = UUID(result["id"])
        pdf.pending_upload = None
        return result

    def _upload_journal(self, pdf):
        return self.ctx.report_dir / f"{pdf.search_token}-upload.json"

    def register(self, *, fixture="primary", marker=None, corrupt=False, unique_identifier=False):
        nonce = uuid4().hex
        identifier = self.scenario["identifier"]
        if unique_identifier:
            identifier = f"{identifier.split('-')[0]}-AUTO-{nonce[:12].upper()}"
        content = (f"%PDF-1.7\n% damaged test PDF {nonce}\n".encode() if corrupt
                   else _pdf(self.ctx.role, nonce, fixture=fixture, marker=marker,
                             identifier=identifier if unique_identifier else None))
        pdf = _OwnedPdf(f"ontology-auto-{nonce}.pdf", content, identifier)
        # Register before POST so a timeout can still recover a committed upload by its owned digest.
        self.ctx.defer_wait("document work terminal", lambda: self._wait_for_owned(pdf))
        self.ctx.defer_cleanup("owned document data", lambda: self._cleanup(pdf))
        return pdf

    def job(self, job_id):
        return self.read(f"/document-jobs/{job_id}")

    def wait_job(self, job_id):
        return _poll(lambda: self.job(job_id), lambda row: row["status"] == "failed" or (
            row["status"] == "succeeded" and row["result"]["extractionStatus"] in EXTRACTION_END
        ), "owned parse or extraction did not reach a terminal state")

    def check_bytes(self, path, pdf, *, private=False):
        response = self._request("GET", path)
        assert response.headers["content-type"] == "application/pdf"
        assert response.headers["content-disposition"].startswith("inline;")
        assert response.headers["x-content-type-options"] == "nosniff"
        if private:
            assert response.headers["cache-control"] == "private, no-store"
        assert sha256(response.content).hexdigest() == pdf.digest, "original PDF SHA-256 differs"
        assert response.content == pdf.content, "original PDF bytes differ"

    def check_inflight_preview(self, queued, pdf):
        job_id = queued["id"]
        assert queued["status"] == "queued" and queued["attempt"] == 1
        self.check_bytes(f"/document-jobs/{job_id}/source", pdf, private=True)
        after = self.job(job_id)
        assert (after["id"], after["attempt"]) == (job_id, queued["attempt"])
        if after["status"] not in PARSE_IN_FLIGHT:
            raise EnvironmentBlocked("the submitted job completed before the preview window could be verified")

    def check_parsed(self, job_id, pdf, *, extraction="succeeded"):
        details = self.wait_job(job_id)
        assert details["status"] == "succeeded" and details["documentId"]
        result = details["result"]
        assert result["extractionStatus"] == extraction
        assert result["page_count"] == 2 and [page["page"] for page in result["pages"]] == [1, 2]
        assert all(page["chunks"] for page in result["pages"])
        if self.ctx.role == "buyer":
            assert any(table for table in result["pages"][0]["tables"])
        self.check_bytes(f"/documents/{details['documentId']}", pdf)
        return details

    def facts(self, document):
        return [row for row in self.read()["facts"] if row["documentId"] == document]

    def check_facts(self, document, pdf, *, live=False):
        rows = self.facts(document)
        pages = PdfReader(BytesIO(pdf.content)).pages
        matches = []
        for sample in self.scenario["facts"]:
            expected = extraction_fact(self.scenario, sample)
            for key in ("subject", "excerpt"):
                expected[key] = expected[key].replace(self.scenario["identifier"], pdf.identifier)
            excerpt = expected.pop("excerpt")
            found = [row for row in rows if all(row[key] == value for key, value in expected.items()) and (
                excerpt in row["excerpt"] if live else excerpt == row["excerpt"]
            )]
            assert len(found) == 1, "expected structured fact with a physical-page excerpt"
            row = found[0]
            assert row["file"] == pdf.filename
            assert row["excerpt"] in " ".join(pages[row["page"] - 1].extract_text().split())
            assert (row["status"], row["publicationStatus"]) == ("pending", "unpublished")
            matches.append(row)
        if not live:
            assert len(rows) == len(matches)
        return matches

    def approve(self, rows):
        result = self.post("/approvals", json={"ids": [row["id"] for row in rows]})
        assert (result["published"], result["failed"]) == (len(rows), 0)

    def check_graph(self, published, pending=()):
        ids = [row["id"] for row in [*published, *pending]]
        expected = {row["id"]: {field: row[field] for field in GRAPH_FIELDS} for row in published}
        assert self.graph.read_facts(ids) == expected, "approved collection differs from the selected facts"

    def search(self, identifier, *, cursor=None, q=None):
        params = {"identifierType": self.scenario["identifier_type"], "identifier": identifier}
        if cursor is not None:
            params["cursor"] = cursor
        if q is not None:
            params["q"] = q
        return self.read("/facts/search", params=params)

    def check_formal_sources(self, identifier, expected):
        remaining = {row["id"]: row for row in expected}
        cursor = None
        for _ in range(40):
            result = self.search(identifier, cursor=cursor)
            for row in result["items"]:
                if source := remaining.pop(row["id"], None):
                    assert {key: row[key] for key in SOURCE_FIELDS} == {key: source[key] for key in SOURCE_FIELDS}
            if not remaining:
                return
            cursor = result["nextCursor"]
            if not cursor:
                break
        raise AssertionError("formal search missed a selected source")

    def _owned_rows(self, connection, pdf, *, lock=False):
        suffix = " FOR UPDATE" if lock else ""
        scope = (self.company, pdf.digest)
        jobs = connection.execute("""
            SELECT id,filename,attempt,status,document_id,result->>'extractionStatus' AS extraction,
                   extraction_started_at FROM document_jobs WHERE company_id=%s AND sha256=%s
        """ + suffix, scope).fetchall()
        documents = connection.execute("""
            SELECT id,filename FROM source_documents WHERE company_id=%s AND sha256=%s
        """ + suffix, scope).fetchall()
        assert len(jobs) <= 1 and len(documents) <= 1, "owned PDF matched multiple versions"
        assert all(row["filename"] == pdf.filename for row in jobs + documents), "owned PDF filename differs"
        job = jobs[0] if jobs else None
        document = documents[0]["id"] if documents else None
        if job and "/document-jobs" in pdf.confirmed_uploads:
            assert job["id"] == pdf.confirmed_uploads["/document-jobs"]
        if document and "/documents" in pdf.confirmed_uploads:
            assert document == pdf.confirmed_uploads["/documents"]
        if job and job["document_id"]:
            assert job["document_id"] == document, "job references another source document"
        index = None
        if document:
            index = connection.execute("""
                SELECT status,claimed_at FROM document_search_state WHERE (company_id,document_id)=(%s,%s)
            """ + suffix, (self.company, document)).fetchone()
        return job, document, index

    @staticmethod
    def _terminal(job, _document, index):
        return (job is None or (
            job["extraction_started_at"] is None
            and (job["status"] == "failed" or
                 (job["status"] == "succeeded" and job["extraction"] in EXTRACTION_END))
        )) and (index is None or (index["status"] != "indexing" and index["claimed_at"] is None))

    def _wait_for_owned(self, pdf):
        if pdf.prior_result_can_mask_upload:
            raise EnvironmentBlocked("the earlier upload cannot establish the outcome of a duplicate request")

        def inspect():
            with self.ctx.database() as connection:
                return self._owned_rows(connection, pdf)

        def ready(value):
            job, document, _index = value
            submitted = {*pdf.confirmed_uploads, pdf.pending_upload}
            if "/document-jobs" in submitted and job is None:
                return False
            if "/documents" in submitted and document is None:
                return False
            return self._terminal(*value)

        _poll(inspect, ready, "owned upload, job or index terminal state could not be verified")

    def _cleanup(self, pdf):
        with self.ctx.database() as connection:
            job, document, index = self._owned_rows(connection, pdf)
        assert self._terminal(job, document, index)
        if index and index["status"] != "private":
            result = self.post(f"/documents/{document}/searchability", json={"enabled": False})
            assert result["status"] == "private"
        if job:
            for attempt in range(1, job["attempt"] + 1):
                self.graph.remove_job_documents(job["id"], attempt)
        with self.ctx.database() as connection:
            job, document, current = self._owned_rows(connection, pdf, lock=True)
            assert self._terminal(job, document, current)
            assert not current or current["status"] == "private"
            if job:
                connection.execute("DELETE FROM document_jobs WHERE (company_id,id)=(%s,%s)",
                                   (self.company, job["id"]))
            facts = []
            if document:
                scope = (self.company, document)
                facts = connection.execute("""
                    SELECT id FROM abox_facts WHERE (company_id,document_id)=(%s,%s) AND status='approved'
                """, scope).fetchall()
                connection.execute("""
                    DELETE FROM fact_identifiers WHERE company_id=%s AND fact_id IN (
                        SELECT id FROM abox_facts WHERE (company_id,document_id)=(%s,%s)
                    )
                """, (self.company, *scope))
                connection.execute("DELETE FROM abox_facts WHERE (company_id,document_id)=(%s,%s)", scope)
                connection.execute("DELETE FROM document_search_state WHERE (company_id,document_id)=(%s,%s)", scope)
                connection.execute("DELETE FROM document_chunks WHERE (company_id,document_id)=(%s,%s)", scope)
                connection.execute("DELETE FROM source_documents WHERE (company_id,id)=(%s,%s)", scope)
        if job:
            self._request("GET", f"/document-jobs/{job['id']}", status=404)
        if document:
            self._request("GET", f"/documents/{document}", status=404)
        if facts or index:
            report = self.ctx.report_dir / f"{pdf.search_token}-cleanup.json"
            report.write_text(json.dumps({
                "role": self.ctx.role,
                "documentId": str(document),
                "businessRowsRemoved": True,
                "originalSearchRevoked": index is not None,
                "formalTriplesPhysicalRemoval": "unverified" if facts else "not_applicable",
                "originalVectorsPhysicalRemoval": "unverified" if index else "not_applicable",
            }, indent=2) + "\n", encoding="utf-8")
        self._upload_journal(pdf).unlink(missing_ok=True)


def document_upload(ctx: CaseContext):
    case = _DocumentCase(ctx)
    pdf = case.register()
    different = case.register()
    job = case.upload(pdf)
    case.check_inflight_preview(job, pdf)
    duplicate = case.upload(pdf, filename=f"renamed-{pdf.filename}")
    assert (duplicate["id"], duplicate["filename"]) == (job["id"], pdf.filename)
    other = case.upload(different, filename=different.filename)
    assert other["id"] != job["id"] and different.digest != pdf.digest
    first = case.check_parsed(job["id"], pdf)
    second = case.check_parsed(other["id"], different)
    assert first["documentId"] != second["documentId"]
    case.check_facts(first["documentId"], pdf)
    case.check_facts(second["documentId"], different)


def document_preview_retry(ctx: CaseContext):
    case = _DocumentCase(ctx)
    response = case.post("/document-jobs", status=422, files={"file": ("plain.pdf", b"not a PDF", "application/pdf")})
    assert response["detail"] == "请上传 PDF"
    corrupt = case.register(corrupt=True)
    broken = case.upload(corrupt)
    path = f"/document-jobs/{broken['id']}"
    detail = case.read(f"{path}/source", status=422)["detail"]
    assert detail["code"] == "pdf_unreadable"
    failed = case.wait_job(broken["id"])
    assert failed["status"] == "failed" and failed["error"] and failed["documentId"] is None
    repeated = case.post(f"{path}/retry", status=202)
    assert (repeated["id"], repeated["attempt"], repeated["status"]) == (broken["id"], 2, "queued")
    final = case.wait_job(broken["id"])
    assert (final["status"], final["attempt"], final["documentId"]) == ("failed", 2, None)

    pdf = case.register(marker="retry")
    job = case.upload(pdf)
    first = case.check_parsed(job["id"], pdf, extraction="failed")
    assert first["result"]["extractionError"] and not case.facts(first["documentId"])
    path = f"/document-jobs/{job['id']}"
    case.check_bytes(f"{path}/source", pdf, private=True)
    retried = case.post(f"{path}/retry-extraction", status=202)
    assert (retried["id"], retried["attempt"], retried["documentId"]) == (job["id"], 1, first["documentId"])
    assert retried["result"]["extractionStatus"] == "queued"
    recovered = case.check_parsed(job["id"], pdf)
    assert recovered["documentId"] == first["documentId"]
    case.check_facts(recovered["documentId"], pdf)


def document_sync_compat(ctx: CaseContext):
    case = _DocumentCase(ctx)
    pdf = case.register()
    uploaded = case.upload(pdf, path="/documents", status=200)
    document = uploaded["id"]
    facts = case.check_facts(document, pdf)
    assert uploaded["count"] == len(facts)
    assert case.upload(pdf, path="/documents", status=200, filename=f"renamed-{pdf.filename}") == {
        "id": document, "existing": True, "tboxRevision": uploaded["tboxRevision"],
    }
    async_job = case.upload(pdf)
    parsed = case.check_parsed(async_job["id"], pdf)
    assert parsed["documentId"] == document and parsed["result"]["existingDocument"] is True
    assert case.check_facts(document, pdf) == facts
    case.approve(facts[:1])
    case.check_graph(facts[:1], facts[1:])
    case.check_formal_sources(pdf.identifier, facts[:1])

    fixture = MANIFEST["cases"][f"{ctx.role}-primary"]
    historical = next((row for row in case.read()["facts"] if row["file"] == fixture["pdf"]
                       and row["publicationStatus"] == "published"
                       and row["excerpt"] == facts[0]["excerpt"] and row["page"] == facts[0]["page"]), None)
    assert historical is not None, "historical synthetic fixture is missing"
    case.check_formal_sources(pdf.identifier, [historical])
    source = case._request("GET", f"/documents/{historical['documentId']}")
    assert source.content == (ROOT / fixture["pdf"]).read_bytes()


def abox_scoped_review(ctx: CaseContext):
    case = _DocumentCase(ctx)
    first, second = case.register(), case.register(fixture="peer")
    doc_a = case.check_parsed(case.upload(first)["id"], first)["documentId"]
    doc_b = case.check_parsed(case.upload(second)["id"], second)["documentId"]
    facts_a, facts_b = case.check_facts(doc_a, first), case.check_facts(doc_b, second)
    case.check_graph([], facts_a + facts_b)
    case.approve(facts_a[:1])
    case.check_graph(facts_a[:1], facts_a[1:] + facts_b)
    case.approve(facts_b)
    case.check_graph(facts_a[:1] + facts_b, facts_a[1:])
    assert [row["id"] for row in case.facts(doc_a) if row["status"] == "pending"] == [facts_a[1]["id"]]
    assert {row["id"] for row in case.facts(doc_b) if row["publicationStatus"] == "published"} == {
        row["id"] for row in facts_b
    }
    case.check_formal_sources(first.identifier, facts_a[:1] + facts_b)


def search_formal(ctx: CaseContext):
    case = _DocumentCase(ctx)
    pdf = case.register()
    document = case.check_parsed(case.upload(pdf)["id"], pdf)["documentId"]
    facts = case.check_facts(document, pdf)
    case.approve(facts)
    case.check_graph(facts)
    normalized_input = " " + "".join(chr(ord(char) + 0xFEE0) for char in pdf.identifier.lower()) + " "
    case.check_formal_sources(normalized_input, facts)
    nonce = pdf.search_token.removeprefix("ontology-auto-")
    question = case.scenario["formal_question"] + f"\nOntology task7 auto invalid citation {nonce}"
    assert case.post("/questions", json={
        "question": question,
        "identifierType": case.scenario["identifier_type"],
        "identifier": normalized_input,
    }) == EMPTY_ANSWER

    with ctx.database() as connection:
        # Model a date-sorted history larger than the old scan window, plus exact matches missing from graph readback.
        # All SQL scaffolding belongs to this fresh document and is removed with it.
        connection.execute("""
            UPDATE abox_facts SET published_at='2000-01-01 UTC'
            WHERE (company_id,document_id)=(%s,%s) AND id=ANY(%s::uuid[])
        """, (case.company, document, [row["id"] for row in facts]))
        scaffold = connection.execute("""
            INSERT INTO abox_facts(company_id,id,document_id,subject,subject_type,predicate,predicate_iri,
                                   predicate_kind,object,page,excerpt,status,publication_status,published_at)
            SELECT f.company_id,gen_random_uuid(),f.document_id,
                   CASE WHEN i <= 25 THEN f.subject ELSE %s || '-' || i END,
                   f.subject_type,f.predicate,f.predicate_iri,f.predicate_kind,f.object,f.page,f.excerpt,
                   'approved','published',now()
            FROM abox_facts f CROSS JOIN generate_series(1,226) AS seq(i)
            WHERE (f.company_id,f.document_id,f.id)=(%s,%s,%s)
            RETURNING id,subject
        """, (pdf.search_token.upper(), case.company, document, facts[0]["id"])).fetchall()
        assert len(scaffold) == 226
        mapping = connection.execute("""
            SELECT mapping_version,kind FROM fact_identifiers WHERE (company_id,fact_id,kind,value_normalized)
                =(%s,%s,%s,%s) AND mapping_version=coalesce((
                    SELECT version FROM fact_identifier_profiles WHERE company_id=%s AND active
                ),'1')
        """, (case.company, facts[0]["id"], case.scenario["identifier_type"], pdf.identifier, case.company)).fetchone()
        assert mapping is not None
        with connection.cursor() as cursor:
            cursor.executemany("""
                INSERT INTO fact_identifiers(company_id,fact_id,mapping_version,kind,value_normalized)
                VALUES (%s,%s,%s,%s,%s)
            """, [(case.company, row["id"], mapping["mapping_version"], mapping["kind"], row["subject"])
                  for row in scaffold])

    first = case.search(normalized_input, q=pdf.search_token)
    assert not first["items"] and first["nextCursor"], "graph-missing rows must preserve the SQL cursor"
    second = case.search(normalized_input, q=pdf.search_token, cursor=first["nextCursor"])
    by_id = {row["id"]: row for row in second["items"]}
    assert not set(by_id).intersection(str(row["id"]) for row in scaffold)
    for fact in facts:
        assert {key: by_id[fact["id"]][key] for key in SOURCE_FIELDS} == {key: fact[key] for key in SOURCE_FIELDS}

    # A row that has real graph evidence still fails verification when its SQL evidence disagrees.
    changed = facts[0]
    with ctx.database() as connection:
        connection.execute("""
            UPDATE abox_facts SET excerpt=excerpt || ' [SQL-only mismatch]'
            WHERE (company_id,document_id,id)=(%s,%s,%s)
        """, (case.company, document, changed["id"]))
    case.check_graph(facts)
    after = case.search(normalized_input, q=pdf.search_token, cursor=first["nextCursor"])
    ids = {row["id"] for row in after["items"]}
    assert changed["id"] not in ids and facts[1]["id"] in ids


def search_original(ctx: CaseContext):
    case = _DocumentCase(ctx)
    pdf = case.register(marker="fail", unique_identifier=True)
    job = case.upload(pdf)
    document = case.check_parsed(job["id"], pdf, extraction="failed")["documentId"]
    assert not case.facts(document)
    assert not case.search(pdf.identifier)["items"]

    def hits():
        return case.read("/document-search", params={"q": pdf.identifier})["items"]

    assert all(row["documentId"] != document for row in hits())
    visibility = f"/documents/{document}/searchability"
    assert case.post(visibility, json={"enabled": True})["status"] == "indexing"

    def state():
        with ctx.database() as connection:
            _, actual, index = case._owned_rows(connection, pdf)
        assert str(actual) == document and index is not None
        return index

    indexed = _poll(state, lambda row: row["status"] != "indexing" and row["claimed_at"] is None,
                    "original index did not terminate")
    assert indexed["status"] == "searchable"
    source = next((row for row in hits() if row["documentId"] == document and row["page"] == 1
                   and pdf.identifier in row["excerpt"]), None)
    assert source and source["file"] == pdf.filename and source["chunkId"]

    peer_id = ctx.credentials(identity="peer").company_id
    assert peer_id and peer_id != case.company
    peer = ctx.session(identity="peer")
    assert peer.get(case.path + f"/documents/{document}").status_code == 403
    peer_path = f"/api/companies/{quote(peer_id, safe='')}"
    assert peer.get(peer_path + f"/documents/{document}").status_code == 404
    assert peer.get(case.path + f"/document-jobs/{job['id']}/source").status_code == 403
    for scope, status in ((case.path, 403), (peer_path, 200)):
        response = peer.get(scope + "/document-search", params={"q": pdf.identifier}, timeout=45)
        assert response.status_code == status
        if status == 200:
            assert all(row["documentId"] != document for row in response.json()["items"])

    assert case.post(visibility, json={"enabled": False})["status"] == "private"
    assert state()["status"] == "private" and all(row["documentId"] != document for row in hits())
    assert not case.search(pdf.identifier)["items"]


def live_extraction(ctx: CaseContext):
    case = _DocumentCase(ctx, mode="live")
    pdf = case.register(unique_identifier=True)
    document = case.check_parsed(case.upload(pdf)["id"], pdf)["documentId"]
    case.check_graph([], case.check_facts(document, pdf, live=True))


def live_formal_citation(ctx: CaseContext):
    case = _DocumentCase(ctx, mode="live")
    pdf = case.register(unique_identifier=True)
    document = case.check_parsed(case.upload(pdf)["id"], pdf)["documentId"]
    facts = case.check_facts(document, pdf, live=True)
    case.approve(facts)
    case.check_graph(facts)
    case.check_formal_sources(pdf.identifier, facts)
    result = case.post("/questions", timeout=120, json={
        "question": case.scenario["formal_question"].replace(case.scenario["identifier"], pdf.identifier),
        "identifierType": case.scenario["identifier_type"],
        "identifier": pdf.identifier,
    })
    assert isinstance(result["answer"], str) and result["answer"].strip()
    assert result["sources"], "live formal answer included no evidence"
    expected = {row["id"]: {key: row[key] for key in SOURCE_FIELDS} for row in facts}
    assert all(source == expected.get(source["id"]) for source in result["sources"])
    assert any(source["id"] == facts[0]["id"] and source["page"] == 1 for source in result["sources"])
    (ctx.report_dir / f"{ctx.role}-live-citations.json").write_text(
        json.dumps(result["sources"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


class DocumentLifecycleTests(TestCase):
    def test_missing_result_after_upload_failure_does_not_prove_terminal(self):
        for path in ("/document-jobs", "/documents"):
            for proxy in (False, True):
                with self.subTest(path=path, proxy=proxy), TemporaryDirectory() as directory:
                    case = object.__new__(_DocumentCase)
                    case.company = "auto-buyer"
                    case.path = "/api/companies/auto-buyer"
                    case.ctx = SimpleNamespace(report_dir=Path(directory), database=nullcontext)
                    case._owned_rows = Mock(return_value=(None, None, None))
                    pdf = _OwnedPdf("ontology-auto-attempt.pdf", b"PDF", "TEST-1")

                    def reply(request):
                        if proxy:
                            return httpx.Response(504)
                        raise httpx.ReadTimeout("response lost", request=request)

                    with httpx.Client(base_url="https://ontology-auto.lvh.me",
                                      transport=httpx.MockTransport(reply)) as case.http:
                        with self.assertRaises((EnvironmentBlocked, httpx.ReadTimeout)):
                            case.upload(pdf, path=path, status=200 if path == "/documents" else 202)
                    journal = Path(directory) / f"{pdf.search_token}-upload.json"
                    self.assertEqual(json.loads(journal.read_text(encoding="utf-8"))["sha256"], pdf.digest)
                    with patch(f"{__name__}.monotonic", side_effect=[0, 331]):
                        with self.assertRaises(AssertionError):
                            case._wait_for_owned(pdf)
                    self.assertTrue(journal.is_file())

    def test_finished_job_without_observed_preview_window_blocks(self):
        case = object.__new__(_DocumentCase)
        queued = {"id": "test-job", "attempt": 1, "status": "queued"}
        case.job = Mock(return_value={**queued, "status": "succeeded"})
        case.check_bytes = Mock()
        pdf = _OwnedPdf("ontology-auto-attempt.pdf", b"PDF", "TEST-1")
        with self.assertRaises(EnvironmentBlocked):
            case.check_inflight_preview(queued, pdf)
        case.check_bytes.assert_called_once_with("/document-jobs/test-job/source", pdf, private=True)

    def test_pending_upload_requires_a_terminal_result_for_its_route(self):
        job = {"status": "succeeded", "extraction": "succeeded", "extraction_started_at": None}
        document = uuid4()
        for path, incomplete, complete in (
            ("/document-jobs", (None, document, None), (job, document, None)),
            ("/documents", (None, None, None), (None, document, None)),
        ):
            with self.subTest(path=path):
                case = object.__new__(_DocumentCase)
                case.ctx = SimpleNamespace(database=nullcontext)
                case._owned_rows = Mock(side_effect=[incomplete, complete])
                pdf = _OwnedPdf("ontology-auto-attempt.pdf", b"PDF", "TEST-1", pending_upload=path)
                with patch(f"{__name__}.sleep"):
                    case._wait_for_owned(pdf)
                self.assertEqual(case._owned_rows.call_count, 2)

    def test_previous_result_cannot_resolve_an_uncertain_duplicate(self):
        case = object.__new__(_DocumentCase)
        case._owned_rows = Mock()
        pdf = _OwnedPdf("ontology-auto-attempt.pdf", b"PDF", "TEST-1",
                        confirmed_uploads={"/document-jobs": uuid4()}, pending_upload="/document-jobs")
        with self.assertRaises(EnvironmentBlocked):
            case._wait_for_owned(pdf)
        case._owned_rows.assert_not_called()
