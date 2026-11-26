import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

from fastapi.testclient import TestClient
import httpx
from pypdf import PdfReader

ONTOLOGY = Path(__file__).resolve().parent
sys.path[:0] = [str(ONTOLOGY), str(ONTOLOGY.parents[1] / "backend")]

from graph_queries import ANSWER
from main import ANSWER_PROMPT, EXTRACT_PROMPT
from tbox_extraction import PROMPT as TBOX_PROMPT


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

    def test_tbox_extraction_uses_registered_document_evidence(self):
        pdf = PdfReader(ONTOLOGY / "fixtures/buyer-primary.pdf")
        pages = [{"page": i, "text": page.extract_text()} for i, page in enumerate(pdf.pages, 1)]
        response = self.client.post("/v1/chat/completions", json=chat(TBOX_PROMPT, {"pages": pages, "tbox": []}))
        self.assertEqual(response.status_code, 200, response.text)
        candidates = json.loads(response.json()["choices"][0]["message"]["content"])["candidates"]
        self.assertEqual([item["kind"] for item in candidates], ["class", "attribute", "attribute"])
        for item in candidates:
            self.assertIn(item["evidence"][0]["excerpt"], pages[item["evidence"][0]["page"] - 1]["text"])
        self.assertEqual(self.client.post("/v1/chat/completions", json=chat(TBOX_PROMPT, {
            "pages": [{"page": 1, "text": "client private data"}], "tbox": [],
        })).status_code, 400)

    def test_live_tbox_extraction_keeps_the_synthetic_document_boundary(self):
        from fixtures import MANIFEST
        from live_model import app

        role = MANIFEST["roles"]["buyer"]
        pdf = PdfReader(ONTOLOGY / "fixtures/buyer-primary.pdf")
        pages = [{"page": i, "text": page.extract_text()} for i, page in enumerate(pdf.pages, 1)]
        tbox = [{"iri": role["namespace"] + name, **term, "definition": "private definition"}
                for name, term in role["terms"].items()]
        client = self.enterContext(TestClient(app))
        with (
            patch("live_model.vendor_config", return_value=("test-live", "https://provider.invalid", "test-token")),
            patch("live_model.httpx.post") as outbound,
        ):
            outbound.return_value.json.return_value = {"choices": [{"message": {"content": '{"candidates":[]}'}}]}
            rejected = client.post("/v1/chat/completions", json=chat(TBOX_PROMPT, {
                "pages": [{"page": 1, "text": "unregistered private document"}], "tbox": tbox,
            }, model="test-live"))
            self.assertEqual(rejected.status_code, 400)
            outbound.assert_not_called()
            accepted = client.post("/v1/chat/completions", json=chat(TBOX_PROMPT, {
                "filename": "private filename.pdf", "pages": pages, "tbox": tbox,
            }, model="test-live"))
            self.assertEqual(accepted.status_code, 200, accepted.text)
            outbound.assert_called_once()
            content = outbound.call_args.kwargs["json"]["messages"][0]["content"]
            self.assertNotIn("private filename.pdf", content)
            self.assertNotIn("private definition", content)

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

    def test_tbox_revision_fixture_requires_the_queued_definition(self):
        from fixtures import MANIFEST, extraction_fact

        for name in ("buyer-primary", "supplier-primary"):
            sample = MANIFEST["cases"][name]
            role = MANIFEST["roles"][sample["role"]]
            pdf = PdfReader(ONTOLOGY / "fixtures" / sample["pdf"])
            pages = [{"page": i, "text": page.extract_text()} for i, page in enumerate(pdf.pages, 1)]
            marker = "ontology-reg-" + "1" * 32
            pages[0]["text"] += "\nOntology revision input " + marker
            fact = extraction_fact(role, role["facts"][0])
            tbox = [{"kind": "class", "iri": fact["subject_type"]},
                    {"kind": "attribute", "iri": fact["predicate_iri"]}]
            term = {"iri": f"urn:yunhe:{marker}:RevisionCheck", "kind": "class",
                    "label": "修订验收词条", "definition": "ontology revision original"}
            for definition, expected in ((term["definition"], 200), ("ontology revision edited", 400)):
                with self.subTest(role=name, definition=definition):
                    response = self.client.post("/v1/chat/completions", json=chat(EXTRACT_PROMPT, {
                        "tbox": tbox + [{**term, "definition": definition}], "pages": pages,
                    }))
                    self.assertEqual(response.status_code, expected, response.text)

    def test_document_retry_fixture_fails_once_per_valid_nonce(self):
        from io import BytesIO
        from uuid import uuid4
        from fixtures import MANIFEST
        from tests.ontology.test_documents_search import _pdf

        for role in ("buyer", "supplier"):
            with self.subTest(role=role):
                scenario = MANIFEST["roles"][role]
                pdf = PdfReader(BytesIO(_pdf(role, uuid4().hex, marker="retry")))
                pages = [{"page": i, "text": page.extract_text()} for i, page in enumerate(pdf.pages, 1)]
                tbox = [{"kind": term["kind"], "iri": scenario["namespace"] + name}
                        for name, term in scenario["terms"].items()]
                incomplete = chat(EXTRACT_PROMPT, {"tbox": [], "pages": pages})
                self.assertEqual(self.client.post("/v1/chat/completions", json=incomplete).status_code, 400)
                extract = chat(EXTRACT_PROMPT, {"tbox": tbox, "pages": pages})
                first = self.client.post("/v1/chat/completions", json=extract)
                self.assertEqual(first.status_code, 400)
                self.assertIn("Task 7", first.json()["error"]["message"])
                for _ in range(2):
                    success = self.client.post("/v1/chat/completions", json=extract)
                    self.assertEqual(success.status_code, 200)
                    payload = json.loads(success.json()["choices"][0]["message"]["content"])
                    self.assertEqual([fact["excerpt"] for fact in payload["facts"]],
                                     [fact["excerpt"] for fact in scenario["facts"]])

    def test_invalid_citation_fixture_requires_exact_formal_question_and_evidence(self):
        from fixtures import MANIFEST

        role = MANIFEST["roles"]["buyer"]
        base = role["formal_question"]
        marker = "Ontology task7 auto invalid citation " + "1" * 32
        fact = {key: role["facts"][0][key] for key in ("subject", "object", "excerpt")}
        facts = [{**fact, "id": "real-one"}, {**fact, "id": "real-two"}]
        response = self.client.post("/v1/chat/completions", json=chat(ANSWER_PROMPT, {
            "question": base + "\n" + marker, "facts": facts,
        }))
        self.assertEqual(response.status_code, 200)
        reply = json.loads(response.json()["choices"][0]["message"]["content"])
        self.assertEqual(reply["citations"], ["00000000-0000-0000-0000-000000000000"])
        for system, question, supplied in (
            (ANSWER_PROMPT, base + "\n" + marker, []),
            (ANSWER_PROMPT, "Unknown question\n" + marker, facts),
            (ANSWER_PROMPT, base + " " + marker, facts),
            (ANSWER, role["graph_question"] + "\n" + marker, facts),
        ):
            with self.subTest(system=system, question=question, supplied=supplied):
                rejected = self.client.post("/v1/chat/completions", json=chat(system, {
                    "question": question, "facts": supplied,
                }))
                self.assertEqual(rejected.status_code, 400)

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
    def test_wsl_first_init_seeds_only_manual_login_passwords(self):
        from test_env_bootstrap import install_example, load_config

        with TemporaryDirectory() as directory, patch("platform.release", return_value="6.18.33.2-microsoft-standard-WSL2"):
            state = Path(directory)
            install_example(state)
            config_path = state / "test-config.toml"
            config = load_config(config_path)
            self.assertEqual(config.manual.platform_admin.password, "Ontology-WSL-Admin!")
            self.assertEqual([company.admins[0].password for company in config.manual.companies[:2]],
                             ["Ontology-WSL-Company!"] * 2)
            manual_defaults = {"Ontology-WSL-Admin!", "Ontology-WSL-Company!"}
            self.assertTrue(manual_defaults.isdisjoint(
                [config.auto.platform_admin.password, *(admin.password for company in config.auto.companies for admin in company.admins),
                 *(company.admins[0].password for company in config.manual.companies[2:])]
            ))
            for password in manual_defaults:
                self.assertNotIn(password, config_path.read_text(encoding="utf-8"))

    def test_first_init_preserves_existing_passwords_and_rerun_keeps_config(self):
        from test_env_bootstrap import atomic_write, install_example, load_config

        with TemporaryDirectory() as directory, patch("platform.release", return_value="6.18.33.2-microsoft-standard-WSL2"):
            state = Path(directory)
            secrets_dir = state / "secrets"
            secrets_dir.mkdir()
            admin_password = secrets_dir / "manual-admin-password"
            company_password = secrets_dir / "manual-company-password"
            atomic_write(admin_password, "already-set-local-admin\n")
            install_example(state)
            config_path = state / "test-config.toml"
            self.assertEqual(load_config(config_path).manual.platform_admin.password, "already-set-local-admin")
            atomic_write(company_password, "updated-local-company\n")
            previous = config_path.read_bytes()
            install_example(state)
            self.assertEqual(config_path.read_bytes(), previous)
            config = load_config(config_path)
            self.assertEqual(config.manual.platform_admin.password, "already-set-local-admin")
            self.assertEqual(config.manual.companies[0].admins[0].password, "updated-local-company")

    def test_first_init_outside_wsl_keeps_random_manual_passwords(self):
        from test_env_bootstrap import install_example, load_config

        with TemporaryDirectory() as directory, patch("platform.release", return_value="6.12.0-generic"):
            state = Path(directory)
            install_example(state)
            manual = load_config(state / "test-config.toml").manual
            self.assertNotEqual(manual.platform_admin.password, "Ontology-WSL-Admin!")
            self.assertNotEqual(manual.companies[0].admins[0].password, "Ontology-WSL-Company!")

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

    def test_empty_cleanup_replays_after_database_drop_without_runtime_env(self):
        from contextlib import nullcontext
        from test_env_bootstrap import allocation, atomic_write, cleanup_empty, empty_settings
        from test_env_bootstrap import postgres_owner, save_allocation

        with TemporaryDirectory() as directory:
            state = Path(directory)
            settings = empty_settings(state, "interrupted", create=True)
            database = settings.database
            record = allocation(state, settings)
            record.update(role_intent=True, database_intent=True)
            save_allocation(state, record)
            atomic_write(state / "compose.env", "ONTOLOGY_POSTGRES_PASSWORD=synthetic\n")
            atomic_write(state / "empty" / "database-password", "synthetic\n")
            manager = SimpleNamespace(database=True, role=True, drop_role_fails=True, drops=[])

            def execute(statement, parameters=None):
                query = statement if isinstance(statement, str) else statement.as_string()
                if query.startswith("SELECT shobj_description"):
                    self.assertEqual(parameters, (database,))
                    row = (postgres_owner(settings, record),) if manager.role else None
                elif query.startswith("SELECT pg_get_userbyid"):
                    self.assertEqual(parameters, (database,))
                    row = (database,) if manager.database else None
                elif query.startswith("SELECT current_database()"):
                    row = (database, database)
                elif query.startswith("SELECT to_regclass"):
                    row = (None,)
                elif query == f'DROP DATABASE "{database}"':
                    self.assertTrue(manager.database)
                    manager.database = False
                    manager.drops.append("database")
                    row = None
                elif query == f'DROP ROLE "{database}"':
                    if manager.drop_role_fails:
                        raise RuntimeError("interrupted")
                    manager.role = False
                    manager.drops.append("role")
                    row = None
                else:
                    self.fail(query)
                return SimpleNamespace(fetchone=lambda: row)

            connection = SimpleNamespace(execute=execute)
            system = SimpleNamespace(post=lambda *_args, **_kwargs: {"workspaces": []})
            with (patch("test_env_bootstrap.postgres_admin", side_effect=lambda _: nullcontext(connection)),
                  patch("test_env_bootstrap.psycopg.connect", side_effect=lambda **_: nullcontext(connection)),
                  patch("test_env_bootstrap._read_token", return_value="synthetic"),
                  patch("test_env_bootstrap._Gateway", return_value=system)):
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    cleanup_empty(state, settings, "interrupted")
                progress = allocation(state, settings)
                self.assertTrue(progress["cleaning"] and progress["database_dropped"])
                self.assertFalse(progress["role_dropped"])
                manager.drop_role_fails = False
                cleanup_empty(state, settings, "interrupted")
            self.assertEqual(manager.drops, ["database", "role"])
            transcript = json.loads((state / "empty-cleanup-interrupted.json").read_text())
            self.assertEqual(transcript["database_id"], database)
            self.assertTrue(transcript["database_dropped"] and transcript["role_dropped"])
            self.assertFalse((state / "empty" / "run-id").exists())

    def test_empty_cleanup_refuses_role_without_allocation_ownership(self):
        from fixtures import FixtureBlocked
        from test_env_bootstrap import allocation, empty_pg_scope, empty_settings
        with TemporaryDirectory() as directory:
            state = Path(directory)
            settings = empty_settings(state, "collision", create=True)
            rows = iter([("some-other-owner",), (settings.database,)])
            connection = SimpleNamespace(execute=lambda *_: SimpleNamespace(fetchone=lambda: next(rows)))
            with self.assertRaises(FixtureBlocked):
                empty_pg_scope(connection, settings, allocation(state, settings))

    def test_preflight_only_empty_cleanup_needs_no_external_dependencies(self):
        from test_env_bootstrap import cleanup_empty, empty_settings
        with TemporaryDirectory() as directory:
            state = Path(directory)
            settings = empty_settings(state, "preflight_only", create=True)
            with (patch("test_env_bootstrap.postgres_admin") as postgres,
                  patch("test_env_bootstrap._Gateway") as gateway):
                cleanup_empty(state, settings, "preflight_only")
            postgres.assert_not_called()
            gateway.assert_not_called()
            transcript = json.loads((state / "empty-cleanup-preflight_only.json").read_text())
            self.assertEqual(transcript["workspaces"], [])
            self.assertEqual(transcript["verified_absent_workspaces"], sorted(
                company.workspace for company in settings.companies
            ))
            self.assertFalse((state / "empty" / "run-id").exists())

    def test_same_mode_processor_recovery_does_not_wait_for_application_queue(self):
        bash = (Path(os.getenv("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
                if os.name == "nt" else shutil.which("bash"))
        if not bash or not Path(bash).is_file():
            self.skipTest("requires local Bash")
        script = ONTOLOGY.parents[1] / "deploy/ontology-wsl/ontology-wsl"
        source = script.read_text(encoding="utf-8")
        helper = source[source.index("recover_model_processors()"):source.index("\npause_admission()")]
        control = """
lane=auto mode=live
running_container() { [[ "$1" == tg-model-fixed ]] || echo live-existing; }
docker() { echo unhealthy; }
dc() { echo "$*"; }
bootstrap() { echo "$*"; }
"""
        result = subprocess.run([bash, "-s"], input=control + helper + "\nrecover_model_processors\n",
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "restart --no-deps tg-model-live-auto",
            "up -d --no-recreate --pull never --wait --wait-timeout 120 tg-model-fixed tg-model-live-auto",
            "verify-model --mode live",
        ])

    def test_idle_failure_restores_admission_without_stopping_worker(self):
        bash = (Path(os.getenv("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
                if os.name == "nt" else shutil.which("bash"))
        if not bash or not Path(bash).is_file():
            self.skipTest("requires local Bash")
        script = ONTOLOGY.parents[1] / "deploy/ontology-wsl/ontology-wsl"
        source = script.read_text(encoding="utf-8")
        guard = source[source.index("pause_admission()"):source.index("\npublish_ready()")]
        control = """
api=auto-api lane=auto ready=ready.json paused_ready=paused.json
running_container() { echo existing-api; }
dc() { printf '%s %s\\n' "$1" "$*" >>events; }
bootstrap() {
  [[ "$1" == check-idle && ! -e "$ready" && -f "$paused_ready" ]] || exit 7
  printf '%s\\n' 'checked while closed' >>events
  return 2
}
blocked() { exit 2; }
"""
        with TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "ready.json"
            marker.write_text("known-ready", encoding="utf-8")
            outcome = subprocess.run([bash, "-s"], input=control + guard + "\npause_admission check-idle\n",
                                     text=True, cwd=root, capture_output=True, timeout=15)
            self.assertEqual(outcome.returncode, 2, outcome.stderr)
            self.assertEqual(marker.read_text(), "known-ready")
            self.assertEqual((root / "events").read_text().splitlines(), [
                "stop stop --timeout 125 auto-api", "checked while closed", "start start auto-api",
            ])


class TestLiveEgress(unittest.TestCase):
    def setUp(self):
        from live_model import app
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        patcher = patch.dict("os.environ", {
            "ONTOLOGY_LIVE_MODEL": "approved-model",
            "OPENAI_BASE_URL": "https://unit.test/v1",
            "OPENAI_TOKEN": "synthetic-key",
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_egress_only_sends_exact_synthetic_document(self):
        pdf = PdfReader(ONTOLOGY / "fixtures" / "buyer-primary.pdf")
        pages = [{"page": i, "text": page.extract_text()} for i, page in enumerate(pdf.pages, 1)]
        class_iri = "https://kb.yunhezhiyuan.example/buyer/ProcurementContract"
        tbox = [{"iri": class_iri, "kind": "class", "label": "Private text"},
                {"iri": "https://kb.yunhezhiyuan.example/buyer/quantity", "kind": "attribute"},
                {"iri": "https://kb.yunhezhiyuan.example/buyer/deliveryWindow", "kind": "attribute"},
                {"iri": "urn:private", "kind": "class", "definition": "Hidden user data"}]
        with patch("live_model.httpx.post") as outbound:
            for rejected in ([{**pages[0], "text": pages[0]["text"] + " Hidden appendix"}, pages[1]],
                             [*pages, {"page": 3, "text": "Hidden document"}]):
                reply = self.client.post("/v1/chat/completions", json=chat(
                    EXTRACT_PROMPT, {"tbox": tbox, "pages": rejected}, "approved-model"))
                self.assertEqual(reply.status_code, 400)
            outbound.assert_not_called()
            outbound.return_value = httpx.Response(200, request=httpx.Request("POST", "https://unit.test"),
                                                  json={"choices": [{"message": {"content": '{"facts":[]}'}}]})
            reply = self.client.post("/v1/chat/completions", json=chat(
                EXTRACT_PROMPT, {"tbox": tbox, "pages": pages}, "approved-model"))
            self.assertEqual(reply.status_code, 200, reply.text)
            outgoing = outbound.call_args.kwargs["json"]["messages"][0]["content"]
            self.assertIn("PO-9126", outgoing)
            for text in ("Private text", "Hidden user data", "urn:private"):
                self.assertNotIn(text, outgoing)
            generated = "PO-AUTO-0123456789AB"
            stamped = [{**page, "text": page["text"].replace("PO-9126", generated)
                        .replace("Synthetic ontology acceptance data", "")} for page in pages]
            wrong = [stamped[0], {**stamped[1], "text": stamped[1]["text"].replace(generated, "PO-9126")}]
            outbound.reset_mock()
            self.assertEqual(self.client.post("/v1/chat/completions", json=chat(
                EXTRACT_PROMPT, {"tbox": tbox, "pages": wrong}, "approved-model")).status_code, 400)
            outbound.assert_not_called()
            reply = self.client.post("/v1/chat/completions", json=chat(
                EXTRACT_PROMPT, {"tbox": tbox, "pages": stamped}, "approved-model"))
            self.assertEqual(reply.status_code, 200, reply.text)
            outgoing = outbound.call_args.kwargs["json"]["messages"][0]["content"]
            self.assertIn(generated, outgoing)
            self.assertNotIn("PO-9126", outgoing)

    def test_egress_unknown_question_is_rejected_and_citations_are_rebound(self):
        ids = [str(uuid5(NAMESPACE_URL, value)) for value in ("first", "second")]
        facts = [
            {"id": ids[0], "subject": "SUP-NORTH", "predicate": "hidden label", "object": "CAT-DESK",
             "excerpt": "Supplier SUP-NORTH supplies category CAT-DESK."},
            {"id": ids[1], "subject": "CAT-DESK", "predicate": "hidden label", "object": "PO-9126",
             "excerpt": "Category CAT-DESK is ordered under contract PO-9126."},
        ]
        question = "供应商 SUP-NORTH 通过哪个品类关联到合同 PO-9126？"
        with patch("live_model.httpx.post") as outbound:
            reply = self.client.post("/v1/chat/completions", json=chat(
                ANSWER, {"question": question + " Secret text", "facts": facts}, "approved-model"))
            self.assertEqual(reply.status_code, 400)
            outbound.assert_not_called()
            upstream_reply = {"answer": "CAT-DESK", "citations": ["fixture-2", "fixture-1"]}
            outbound.return_value = httpx.Response(200, request=httpx.Request("POST", "https://unit.test"),
                json={"choices": [{"message": {"content": json.dumps(upstream_reply)}}]})
            reply = self.client.post("/v1/chat/completions", json=chat(
                ANSWER, {"question": question, "facts": facts}, "approved-model"))
            self.assertEqual(reply.status_code, 200, reply.text)
            message = reply.json()["choices"][0]["message"]["content"]
            self.assertEqual(json.loads(message)["citations"], ids[::-1])
            outgoing = outbound.call_args.kwargs["json"]["messages"][0]["content"]
            for text in (*ids, "hidden label"):
                self.assertNotIn(text, outgoing)

    def test_registered_generated_formal_question_requires_matching_synthetic_evidence(self):
        from main import ANSWER_PROMPT

        identifier = "DN-AUTO-AABBCCDDEEFF"
        question = f"订单 {identifier} 的发货数量是多少？"
        fact = {"id": str(uuid5(NAMESPACE_URL, "supplier-fixture")), "subject": identifier,
                "object": "18 units", "excerpt": f"Order {identifier} ships 18 units."}
        with patch("live_model.httpx.post") as outbound:
            bad = {**fact, "excerpt": fact["excerpt"] + " private appendix"}
            reply = self.client.post("/v1/chat/completions", json=chat(
                ANSWER_PROMPT, {"question": question, "facts": [bad]}, "approved-model"))
            self.assertEqual(reply.status_code, 400)
            outbound.assert_not_called()
            answer = json.dumps({"answer": "18 units", "citations": ["fixture-1"]})
            outbound.return_value = httpx.Response(200, request=httpx.Request("POST", "https://unit.test"),
                                                  json={"choices": [{"message": {"content": answer}}]})
            reply = self.client.post("/v1/chat/completions", json=chat(
                ANSWER_PROMPT, {"question": question, "facts": [fact]}, "approved-model"))
            self.assertEqual(reply.status_code, 200, reply.text)
            outgoing = outbound.call_args.kwargs["json"]["messages"][0]["content"]
            self.assertIn(identifier, outgoing)
            self.assertNotIn(fact["id"], outgoing)
