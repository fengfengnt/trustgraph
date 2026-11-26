import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from auth import current_user, database
from document_jobs import ParsedDocument
from document_worker import JobFailure, run_once, run_extraction_once
from main import app
from tbox_documents import run_batch_once
from tbox_extraction import extract_batch
from trustgraph_client import TrustGraphError


class BatchModel:
    def __init__(self, responses):
        self.responses = iter(responses)

    def complete_json(self, _, data):
        assert data["pages"]
        return {"candidates": next(self.responses)}


def proposal(kind, label, **extra):
    return {"kind": kind, "label": label, "definition": "采购业务定义",
            "evidence": [{"page": 1, "excerpt": "采购方留存验收记录。"}], **extra}


class ExtractBatchTest(unittest.TestCase):
    def test_prefers_classes_from_the_same_pdf_and_obeys_formal_term_limits(self):
        files = [{"id": str(i), "filename": f"{i}.pdf", "pages": ["采购方留存验收记录。"]} for i in (1, 2)]
        model = BatchModel([
            [proposal("class", "验收记录", definition="设备验收记录"),
             proposal("attribute", "设备验收日期", ownerClass="验收记录", valueType="date"),
             proposal("class", "长" * 81)],
            [proposal("class", "验收记录", definition="服务验收记录"),
             proposal("attribute", "服务验收日期", ownerClass="验收记录", valueType="date"),
             proposal("class", "超长定义", definition="义" * 1001)],
        ])
        rows = extract_batch(model, [], files)
        identities = {row["definition"]: str(row["id"]) for row in rows if row["kind"] == "class"}
        attributes = {row["label"]: row["structure"]["ownerClassId"] for row in rows if row["kind"] == "attribute"}
        self.assertEqual(len(rows), 4)
        self.assertEqual(attributes, {"设备验收日期": identities["设备验收记录"], "服务验收日期": identities["服务验收记录"]})

    def test_previously_confirmed_alias_resolves_to_formal_class_without_a_duplicate(self):
        formal = "f63790bf-fc47-4d7f-9234-c1ac62ded063"
        terms = [{"id": formal, "kind": "class", "iri": "urn:test:receipt", "label": "到货验收单", "aliases": ["验收记录"]}]
        files = [{"id": "file", "filename": "合同.pdf", "pages": ["采购方留存验收记录。"]}]
        model = BatchModel([[
            proposal("class", "验收记录"),
            proposal("attribute", "验收日期", ownerClass="验收记录", valueType="date"),
        ]])
        candidates = extract_batch(model, terms, files)
        self.assertEqual([row["label"] for row in candidates], ["验收日期"])
        self.assertEqual(candidates[0]["structure"]["ownerClassId"], formal)
        conflicting = {"id": str(uuid4()), "kind": "class", "iri": "urn:test:other", "label": "验收记录"}
        model = BatchModel([[proposal("class", "验收记录")]])
        self.assertEqual([item["label"] for item in extract_batch(model, terms + [conflicting], files)], ["验收记录"])

    def test_resolves_batch_classes_and_deduplicates_verified_evidence(self):
        cls = "f63790bf-fc47-4d7f-9234-c1ac62ded063"
        terms = [{"id": cls, "kind": "class", "iri": "urn:test:order", "label": "采购单"}]
        files = [{"id": str(id_), "filename": f"{id_}.pdf", "pages": ["采购方留存验收记录。"]}
                 for id_ in (UUID(int=1), UUID(int=2))]
        model = BatchModel([
            [proposal("relation", "留存记录", sourceClass="urn:test:order", targetClass="验收记录"),
             proposal("attribute", "无效日期", ownerClass="不存在", valueType="date"),
             proposal("class", "不存在", evidence=[{"page": 1, "excerpt": "虚构证据"}])],
            [proposal("class", "验收记录", similarIris=["urn:test:order", "urn:unknown"]),
             proposal("relation", "留存记录", sourceClass="urn:test:order", targetClass="验收记录")],
        ])
        candidates = {term["label"]: term for term in extract_batch(model, terms, files)}
        self.assertEqual(set(candidates), {"验收记录", "留存记录"})
        self.assertEqual(candidates["留存记录"]["structure"], {
            "sourceClassId": cls, "targetClassId": str(candidates["验收记录"]["id"]),
        })
        self.assertEqual(candidates["验收记录"]["similarIris"], ["urn:test:order"])
        self.assertEqual([entry["fileId"] for entry in candidates["留存记录"]["evidence"]],
                         [files[0]["id"], files[1]["id"]])

    def test_batch_http_boundary_is_authenticated_and_company_scoped(self):
        client = TestClient(app)
        path = "/api/companies/supplier/tbox-document-batches"
        self.assertEqual(client.get(path).status_code, 401)
        app.dependency_overrides[current_user] = lambda: {"role": "company_admin", "companyId": "buyer"}
        try:
            self.assertEqual(client.get(path).status_code, 403)
        finally:
            app.dependency_overrides.pop(current_user, None)


@unittest.skipUnless(os.getenv("TBOX_TEST_POSTGRES"), "set TBOX_TEST_POSTGRES for PostgreSQL integration")
class BatchPostgresTest(unittest.TestCase):
    def setUp(self):
        self.dsn = os.environ["TBOX_TEST_POSTGRES"]
        schema = "tbox_test_" + uuid4().hex
        with psycopg.connect(self.dsn) as connection:
            connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(self.drop_schema, schema)
        self.enterContext(patch.dict(os.environ, {
            "DATABASE_URL": make_conninfo(self.dsn, options="-c search_path=" + schema),
            "DOCUMENT_JOBS_COMPANIES": "buyer supplier",
        }))
        with database() as connection:
            ddl = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            connection.execute(ddl)
            connection.execute(ddl)
            connection.execute("INSERT INTO companies(id,name,role) VALUES ('buyer','采购方','buyer'),('supplier','供货方','supplier')")
            connection.execute("""
                INSERT INTO app_users(username,display_name,role,company_id,password_salt,password_hash)
                VALUES ('tester','测试','company_admin','buyer',%s,%s)
            """, (b"", b""))
        app.dependency_overrides[current_user] = lambda: {"username": "tester", "role": "company_admin", "companyId": "buyer"}
        self.addCleanup(app.dependency_overrides.pop, current_user)
        self.client = TestClient(app)
        self.root = "/api/companies/buyer/tbox-document-batches"
        self.pdf = {"file": ("采购手册.pdf", b"%PDF-1.7 fixture")}
        self.parsed = ParsedDocument.model_validate({
            "status": "succeeded", "page_count": 1,
            "pages": [{"page": 1, "id": "page:1", "text": "采购方留存验收记录。",
                       "chunks": [{"id": "chunk:1", "text": "采购方留存验收记录。"}], "tables": []}],
        })

    def drop_schema(self, schema):
        with psycopg.connect(self.dsn) as connection:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))

    def prepare_batch(self, *, check_retry=False):
        created = self.client.post(self.root)
        self.assertEqual(created.status_code, 201, created.text)
        path = self.root + "/" + created.json()["id"]
        response = self.client.post(path + "/files", files=self.pdf)
        self.assertEqual(response.status_code, 202, response.text)
        job_id = response.json()["id"]
        self.assertEqual(self.client.post(path + "/files", files=self.pdf).json()["id"], job_id)
        selection = {"jobIds": [job_id]}
        self.assertEqual(self.client.post(path + "/extract", json=selection).status_code, 422)
        with patch("document_worker.TrustGraph"):
            if check_retry:
                with patch("document_worker.parse_pdf", side_effect=JobFailure("PDF 解析失败")):
                    self.assertTrue(run_once())
                self.assertEqual(self.client.get(path).json()["files"][0]["status"], "failed")
                self.assertEqual(self.client.post(path + f"/files/{job_id}/retry").status_code, 202)
            with patch("document_worker.parse_pdf", return_value=self.parsed):
                self.assertTrue(run_once())
        self.assertFalse(run_extraction_once())
        response = self.client.post(path + "/extract", json=selection)
        self.assertEqual(response.status_code, 202, response.text)
        return path, job_id

    def test_batch_retry_resumes_snapshot_and_jobs_are_separate_from_abox(self):
        path, job_id = self.prepare_batch(check_retry=True)

        def broken(_):
            raise TrustGraphError("fixture model error")

        self.assertTrue(run_batch_once(300, broken))
        self.assertEqual(self.client.get(path).json()["status"], "failed")
        self.assertEqual(self.client.post(path + "/extract", json={"jobIds": [job_id]}).status_code, 202)
        self.assertTrue(run_batch_once(300, lambda _: BatchModel([[proposal("class", "验收记录")]])))
        detail = self.client.get(path).json()
        self.assertEqual(detail["status"], "succeeded")
        self.assertEqual(detail["candidates"][0]["evidence"][0]["fileId"], job_id)
        self.assertFalse(run_batch_once(300))
        self.assertEqual(self.client.get(self.root).json()[0]["pendingCount"], 1)
        abox = "/api/companies/buyer/document-jobs"
        self.assertEqual(self.client.get(abox).json(), [])
        self.assertEqual(self.client.get(abox + "/" + job_id).status_code, 404)
        self.assertNotEqual(self.client.post(abox, files=self.pdf).json()["id"], job_id)
        with database() as connection:
            self.assertEqual(connection.execute("SELECT count(*) AS n FROM abox_facts").fetchone()["n"], 0)

    def test_merge_resolves_dependencies_and_approve_uses_the_candidate_iri_once(self):
        order, official, attribute = (uuid4() for _ in range(3))
        with database() as connection:
            connection.execute("""
                INSERT INTO tbox_terms(company_id,id,kind,label,iri,definition) VALUES
                ('buyer',%s,'class','采购订单','urn:test:order','采购订单'),
                ('buyer',%s,'class','到货验收单','urn:test:receipt','原定义')
            """, (order, official))
            connection.execute("""
                INSERT INTO tbox_terms(company_id,id,kind,label,iri,definition,owner_class_id,value_type)
                VALUES ('buyer',%s,'attribute','结论','urn:test:result','原定义',%s,'text')
            """, (attribute, official))
        path, _ = self.prepare_batch()
        model = BatchModel([[
            proposal("class", "验收记录", similarIris=["urn:test:receipt"]),
            proposal("attribute", "结论", ownerClass="验收记录", valueType="text"),
            proposal("relation", "验收依据", sourceClass="urn:test:order", targetClass="验收记录"),
        ]])
        self.assertTrue(run_batch_once(300, lambda _: model))
        abox = "/api/companies/buyer/document-jobs"
        old_abox = self.client.post(abox, files=self.pdf).json()
        self.assertEqual(old_abox["tboxRevision"], 1)

        def candidates():
            return {row["label"]: row for row in self.client.get(path).json()["candidates"]}

        def decide(row, action, **kwargs):
            return self.client.patch(path + "/candidates/" + row["id"], json={
                "action": action, "version": row["version"], **kwargs,
            })

        terms = candidates()
        cls, rel = terms["验收记录"], terms["验收依据"]
        self.assertEqual(decide(rel, "approve").status_code, 409)
        self.assertEqual(decide(cls, "merge", targetIri="urn:test:receipt", currentRevision=99).status_code, 409)
        response = decide(cls, "merge", targetIri="urn:test:receipt", currentRevision=1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(decide(cls, "merge", targetIri="urn:test:receipt", currentRevision=1).status_code, 200)
        terms = candidates()
        self.assertEqual(terms["验收记录"]["mergedIri"], "urn:test:receipt")
        self.assertEqual(terms["验收依据"]["structure"]["targetClassId"], str(official))
        self.assertEqual(terms["结论"]["structure"]["ownerClassId"], str(official))
        self.assertEqual([term["iri"] for term in terms["结论"]["similar"]], ["urn:test:result"])
        self.assertEqual(decide(terms["结论"], "merge", targetIri="urn:test:result", currentRevision=2).status_code, 200)
        with ThreadPoolExecutor(max_workers=2) as pool:
            approvals = tuple(pool.map(lambda _: decide(rel, "approve", definition="更新后的关系说明"), range(2)))
        self.assertEqual([result.status_code for result in approvals], [200, 200])
        latest_abox = self.client.post(abox, files=self.pdf).json()
        self.assertEqual(latest_abox["tboxRevision"], 3)
        with database() as connection:
            formal = connection.execute("SELECT * FROM tbox_terms WHERE company_id='buyer' AND id=%s", (rel["id"],)).fetchone()
            self.assertEqual((formal["iri"], formal["definition"], formal["target_class_id"]),
                             (rel["iri"], "更新后的关系说明", official))
            self.assertEqual(connection.execute("SELECT tbox_revision FROM companies WHERE id='buyer'").fetchone()["tbox_revision"], 3)
            self.assertEqual(connection.execute("SELECT aliases FROM tbox_terms WHERE id=%s", (official,)).fetchone()["aliases"],
                             ["验收记录"])
            prior = connection.execute("SELECT terms FROM document_jobs WHERE id=%s", (old_abox["id"],)).fetchone()["terms"]
            current = connection.execute("SELECT terms FROM document_jobs WHERE id=%s", (latest_abox["id"],)).fetchone()["terms"]
            self.assertNotIn(rel["iri"], {term["iri"] for term in prior})
            by_iri = {term["iri"]: term for term in current}
            self.assertEqual(by_iri[rel["iri"]]["targetClassIri"], "urn:test:receipt")
            self.assertEqual(by_iri["urn:test:receipt"]["aliases"], ["验收记录"])
            self.assertNotIn("aliases", by_iri["urn:test:order"])
            connection.execute("DELETE FROM document_jobs WHERE purpose='abox'")
        next_path, _ = self.prepare_batch()
        next_model = BatchModel([[proposal("class", "验收记录")]])
        self.assertTrue(run_batch_once(300, lambda _: next_model))
        self.assertEqual(self.client.get(next_path).json()["candidates"], [])

    def test_same_formal_name_is_also_remembered_after_an_explicit_merge(self):
        with database() as connection:
            connection.execute("""
                INSERT INTO tbox_terms(company_id,id,kind,label,iri,definition)
                VALUES ('buyer',%s,'class','验收记录','urn:test:receipt','正式定义')
            """, (uuid4(),))
        path, _ = self.prepare_batch()
        self.assertTrue(run_batch_once(300, lambda _: BatchModel([[proposal("class", "验收记录")]])))
        row = self.client.get(path).json()["candidates"][0]
        response = self.client.patch(path + "/candidates/" + row["id"], json={
            "action": "merge", "version": row["version"], "targetIri": "urn:test:receipt", "currentRevision": 1,
        })
        self.assertEqual(response.status_code, 200, response.text)
        next_path, _ = self.prepare_batch()
        self.assertTrue(run_batch_once(300, lambda _: BatchModel([[proposal("class", "验收记录")]])))
        self.assertEqual(self.client.get(next_path).json()["candidates"], [])
