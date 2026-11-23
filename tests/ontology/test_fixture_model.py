import json
from pathlib import Path
import sys
import unittest
from uuid import NAMESPACE_URL, uuid5

from fastapi.testclient import TestClient
import httpx
from pypdf import PdfReader

ONTOLOGY = Path(__file__).resolve().parent
sys.path[:0] = [str(ONTOLOGY), str(ONTOLOGY.parents[1] / "backend")]

from graph_queries import ANSWER
from main import EXTRACT_PROMPT


def chat(system, prompt, model="ontology-fixed"):
    return {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": system + "\n\n" + json.dumps(prompt)},
        ]}],
    }


class TestFixedProvider(unittest.TestCase):
    def setUp(self):
        from fixture_model import app

        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_fixed_model_unknown_prompt_fails_without_fallback(self):
        for payload in (
            chat("Unsupported system", {}),
            chat(EXTRACT_PROMPT, {"pages": [{"page": 1, "text": "Unknown PDF"}], "tbox": []}),
            chat(ANSWER, {"question": "Unregistered question?", "facts": []}),
            chat(EXTRACT_PROMPT, {}, model="remote-model"),
        ):
            with self.subTest(payload=payload):
                response = self.client.post("/v1/chat/completions", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertIn("message", response.json()["error"])
                self.assertNotIn("choices", response.json())

    def test_extraction_preserves_literal_evidence_and_physical_page(self):
        root = ONTOLOGY / "fixtures"
        pdf = PdfReader(root / "buyer-primary.pdf")
        pages = [{"page": i, "text": page.extract_text()} for i, page in enumerate(pdf.pages, 1)]
        tbox = [{"kind": "class", "iri": "https://kb.yunhezhiyuan.example/buyer/ProcurementContract"},
                {"kind": "attribute", "iri": "https://kb.yunhezhiyuan.example/buyer/quantity"},
                {"kind": "attribute", "iri": "https://kb.yunhezhiyuan.example/buyer/deliveryWindow"}]
        response = self.client.post("/v1/chat/completions", json=chat(EXTRACT_PROMPT, {"tbox": tbox, "pages": pages}))
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        facts = json.loads(data["choices"][0]["message"]["content"])["facts"]
        self.assertEqual([(row["object"], row["page"]) for row in facts], [("24 units", 1), ("Week 41", 2)])
        self.assertEqual(data["choices"][0]["finish_reason"], "stop")
        for fact in facts:
            self.assertIn(fact["excerpt"], pages[fact["page"] - 1]["text"])

    def test_two_hop_answer_cites_only_matching_request_facts(self):
        facts = [
            {"id": "link-2", "subject": "CAT-DESK", "predicate": "品类合同", "object": "PO-9126",
             "excerpt": "Category CAT-DESK is ordered under contract PO-9126."},
            {"id": "unrelated", "subject": "SUP-WEST", "predicate": "供应商供货", "object": "CAT-DESK",
             "excerpt": "Supplier SUP-WEST supplies category CAT-DESK."},
            {"id": "link-1", "subject": "SUP-NORTH", "predicate": "供应商供货", "object": "CAT-DESK",
             "excerpt": "Supplier SUP-NORTH supplies category CAT-DESK."},
        ]
        question = "供应商 SUP-NORTH 通过哪个品类关联到合同 PO-9126？"
        for supplied, expected in ((facts, ["link-1", "link-2"]), (facts[:2], [])):
            with self.subTest(supplied=supplied):
                response = self.client.post("/v1/chat/completions", json=chat(ANSWER, {
                    "question": question, "facts": supplied,
                }))
                self.assertEqual(response.status_code, 200, response.text)
                reply = json.loads(response.json()["choices"][0]["message"]["content"])
                self.assertEqual(reply["citations"], expected)

    def test_vectors_are_stable_nonzero_and_share_text_features(self):
        def vectors(texts):
            response = self.client.post("/api/embed", json={"model": "ontology-fixed", "input": texts})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["embeddings"]

        query, relevant, unrelated, empty = vectors(["PO-9126", "Contract PO-9126 covers 24 units", "acceptance", ""])
        dot = lambda left, right: sum(a * b for a, b in zip(left, right, strict=True))
        self.assertEqual(vectors(["PO-9126"]), [query])
        self.assertGreater(dot(query, relevant), dot(query, unrelated))
        for vector in (query, relevant, unrelated, empty):
            self.assertEqual(len(vector), 384)
            self.assertAlmostEqual(dot(vector, vector), 1)


class TestFixturePreparation(unittest.TestCase):
    def test_empty_run_keeps_separate_private_credentials(self):
        from tempfile import TemporaryDirectory

        from fixtures import FixtureBlocked
        from test_env_bootstrap import empty_settings

        with TemporaryDirectory() as directory:
            state = Path(directory)
            prepared = empty_settings(state, "test_run", create=True)
            self.assertEqual(prepared, empty_settings(state, "test_run"))
            passwords = [prepared.platform_admin.password, *(company.admins[0].password for company in prepared.companies)]
            self.assertEqual(len(set(passwords)), 3)
            with self.assertRaises(FixtureBlocked):
                empty_settings(state, "other_run", create=True)

    def test_live_config_is_lane_scoped_and_requires_https(self):
        from tempfile import TemporaryDirectory

        from test_env_bootstrap import live_credentials
        from fixtures import FixtureBlocked

        with TemporaryDirectory() as directory:
            state = Path(directory)
            key = state / "model.key"
            key.write_text("synthetic-unit-test-credential", encoding="utf-8")
            key.chmod(0o600)
            config = state / "live-auto.toml"
            config.write_text('base_url = "https://example.test/v1"\nmodel = "sample-model"\n'
                              'api_key_file = "model.key"\n', encoding="utf-8")
            config.chmod(0o600)
            self.assertEqual(live_credentials(state, "auto").model, "sample-model")
            with self.assertRaises(FixtureBlocked):
                live_credentials(state, "manual")
            config.write_text(config.read_text(encoding="utf-8").replace("https:", "http:"), encoding="utf-8")
            with self.assertRaises(FixtureBlocked):
                live_credentials(state, "auto")

    def test_fixture_seed_rerun_preserves_manual_edits(self):
        from fixtures import FixtureBlocked, ensure_fixtures

        root = ONTOLOGY / "fixtures"
        original = (root / "buyer-peer.pdf").read_bytes()
        prefix = "/api/companies/manual-buyer-peer"
        paths = {
            prefix: {"terms": [
                {"id": "existing-class", "kind": "class", "label": "手工修改后的采购合同",
                 "iri": "https://kb.yunhezhiyuan.example/buyer/ProcurementContract", "definition": "应保留"},
                {"id": "existing-qty", "kind": "attribute", "label": "采购数量",
                 "iri": "https://kb.yunhezhiyuan.example/buyer/quantity"},
                {"id": "existing-window", "kind": "attribute", "label": "交付周",
                 "iri": "https://kb.yunhezhiyuan.example/buyer/deliveryWindow"},
            ], "facts": [
                {"id": "published-fact", "documentId": "seed-document", "subject": "PO-9126",
                 "subject_type": "https://kb.yunhezhiyuan.example/buyer/ProcurementContract",
                 "predicate_iri": "https://kb.yunhezhiyuan.example/buyer/quantity", "object": "24 units",
                 "file": "buyer-peer.pdf", "page": 1, "excerpt": "Contract PO-9126 covers 24 units.",
                 "publicationStatus": "published",
                 "status": "approved"},
                {"id": "pending-fact", "documentId": "seed-document", "subject": "PO-9126",
                 "subject_type": "https://kb.yunhezhiyuan.example/buyer/ProcurementContract",
                 "predicate_iri": "https://kb.yunhezhiyuan.example/buyer/deliveryWindow", "object": "Week 41",
                 "file": "buyer-peer.pdf", "page": 2, "excerpt": "Contract PO-9126 is scheduled for Week 41.",
                 "publicationStatus": "unpublished",
                 "status": "pending"},
            ]},
            prefix + "/document-jobs": [{"id": "seed-job", "filename": "buyer-peer.pdf"}],
            prefix + "/document-jobs/seed-job": {"status": "succeeded", "documentId": "seed-document",
                                                 "result": {"extractionStatus": "succeeded"}},
            prefix + "/document-jobs/seed-job/source": original,
            prefix + "/documents/seed-document": original,
            prefix + "/facts/search": {"items": [{"id": "published-fact", "documentId": "seed-document",
                "page": 1, "excerpt": "Contract PO-9126 covers 24 units.", "file": "buyer-peer.pdf"}]},
        }
        mutations = []

        def handle(request):
            if request.method != "GET":
                mutations.append((request.method, request.url.path))
                return httpx.Response(500)
            value = paths[request.url.path]
            return httpx.Response(200, content=value) if isinstance(value, bytes) else httpx.Response(200, json=value)

        class BoundClient:
            def for_company(self, fixture_id):
                self_outer.assertEqual(fixture_id, "buyer-peer")
                return "manual-buyer-peer", http

        self_outer = self
        with httpx.Client(base_url="https://testserver", transport=httpx.MockTransport(handle)) as http:
            first = ensure_fixtures(BoundClient(), ("buyer-peer",))
            second = ensure_fixtures(BoundClient(), ("buyer-peer",))
            class_term = paths[prefix]["terms"][0]
            owned = "ontology-fixtures:v1:manual-buyer-peer:" + class_term["iri"]
            class_term.update(id=str(uuid5(NAMESPACE_URL, owned)), iri="urn:operator:procurement-contract")
            with self.assertRaises(FixtureBlocked):
                ensure_fixtures(BoundClient(), ("buyer-peer",))
        self.assertEqual(first, second)
        self.assertEqual(first.companies["buyer-peer"].document_id, "seed-document")
        self.assertEqual(first.companies["buyer-peer"].pending_fact_ids, ("pending-fact",))
        self.assertEqual(mutations, [])

    def test_live_requires_scoped_config_and_idle_queue(self):
        from fixtures import FixtureBlocked, require_live_mode

        with self.assertRaises(FixtureBlocked):
            require_live_mode(scoped_configured=False, job_states=())
        for state in ("queued", "running", "indexing", "building"):
            with self.subTest(state=state), self.assertRaises(FixtureBlocked):
                require_live_mode(scoped_configured=True, job_states=(state,))
        require_live_mode(scoped_configured=True, job_states=("failed", "succeeded"))
