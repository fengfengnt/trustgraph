import json
from contextlib import redirect_stdout
from dataclasses import replace
from hashlib import sha256
from importlib import import_module
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

from tests.ontology.runner import Case, RunReport, load_cases, main, run_cases, select_cases
from tests.ontology.runtime import Credential, EnvironmentBlocked, Target, TargetRuntime, TargetUnavailable


def case(case_id, *, mode="fixed", scope="fixed", roles=("buyer", "supplier"), requires=(),
         supporting_roles=()):
    return Case(case_id, ("document",), roles, mode, scope, requires,
                "tests.ontology.runtime:smoke", "完成选定角色的操作", supporting_roles=supporting_roles)


class SelectionTests(unittest.TestCase):
    def test_unknown_id_and_duplicate_id(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            select_cases([case("base")], ids=["missing"])
        with self.assertRaisesRegex(ValueError, "base"):
            select_cases([case("base"), case("base")])

    def test_dependency_cycle_and_unknown_dependency(self):
        with self.assertRaisesRegex(ValueError, "base"):
            select_cases([case("base", requires=("child",)), case("child", requires=("base",))])
        with self.assertRaisesRegex(ValueError, "missing"):
            select_cases([case("base", requires=("missing",))])

    def test_explicit_and_dependency_mode_conflict(self):
        fixed, live = case("fixture"), case("live", mode="live", requires=("fixture",))
        with self.assertRaisesRegex(ValueError, "live"):
            select_cases([fixed, live], ids=["live"])
        with self.assertRaisesRegex(ValueError, "fixture"):
            select_cases([fixed, live], ids=["live"], mode="live")

    def test_dependency_order_and_supplier_role_binding(self):
        selected = select_cases([
            case("document", requires=("fixture",), supporting_roles=("buyer",)), case("fixture"),
        ], ids=["document"], roles=["supplier"])
        self.assertEqual([(item.case.id, item.roles) for item in selected], [
            ("fixture", ("supplier",)), ("document", ("supplier",)),
        ])
        with self.assertRaisesRegex(ValueError, "buyer-only"):
            select_cases([case("buyer-only", roles=("buyer",))], ids=["buyer-only"], roles=["supplier"])

    def test_catalog_smokes_and_read_only_cli(self):
        catalog = load_cases()
        selected = select_cases(catalog, ids=("smoke.fixed", "smoke.empty"))
        self.assertEqual([(item.case.id, item.case.scope) for item in selected], [
            ("smoke.fixed", "fixed"), ("smoke.empty", "empty"),
        ])
        with tempfile.TemporaryDirectory() as directory:
            reports = Path(directory) / "reports"
            with redirect_stdout(StringIO()) as output:
                self.assertEqual(main(["plan", "--case", "smoke.fixed", "--reports", str(reports)]), 0)
            self.assertEqual(json.loads(output.getvalue())["cases"][0]["id"], "smoke.fixed")
            self.assertFalse(reports.exists())

    def test_plan_requires_only_host_python_standard_library(self):
        result = subprocess.run(
            [sys.executable, "-S", "-m", "tests.ontology.runner", "plan", "--case", "smoke.empty"],
            capture_output=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["cases"][0]["scope"], "empty")


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.reports = Path(self.directory) / "reports"
        self.recovery = Path(self.directory) / "state" / "blocked.json"
        self.fixed = Target("auto", "ontology_auto", ("auto-buyer", "auto-supplier"))
        self.empty = Target("empty", "ontology_empty_unit", ("empty-buyer", "empty-supplier"))
        self.actual_fixed = self.fixed
        self.login_company_kind = "供应商"
        self.calls = []
        self.business_writes = []
        self.restored = []
        self.runtime = TargetRuntime(
            fixed=self.fixed, provision=self.provision, release=self.release,
            credentials={"auto": {"supplier": {"default": Credential("test-supplier", "test-password", "supplier")}}},
            transport=httpx.MockTransport(self.handle),
        )

    def provision(self, run_id):
        self.calls.append(("provision", run_id))
        return self.empty

    def release(self, target):
        self.calls.append(("release", target.database_id))

    def handle(self, request):
        self.calls.append((request.method, request.url.host, request.url.path))
        if request.url.path == "/api/test-ready":
            target = self.actual_fixed if request.url.host == "ontology-auto.lvh.me" else self.empty
            return httpx.Response(200, json={"ready": True, "lane": target.lane,
                                            "database_id": target.database_id,
                                            "workspace_ids": target.workspace_ids})
        self.business_writes.append(request.url.path)
        if request.url.path == "/api/login":
            return httpx.Response(200, headers={"set-cookie": "ontology_session=fake; Secure; Path=/"},
                                  json={"user": {"username": "test-supplier", "role": "company_admin",
                                                 "companyId": "supplier"},
                                        "companies": [{"id": "supplier", "role": self.login_company_kind}]})
        return httpx.Response(200, json={"ok": True})

    def execute(self, cases, run_id, entry):
        return run_cases(select_cases(cases), "fixed", runtime=self.runtime, reports_dir=self.reports,
                         recovery_file=self.recovery, run_id=run_id, resolve_entry=lambda _: entry)

    def test_fixed_runs_reuse_same_database_and_workspaces(self):
        def entry(ctx):
            ctx.client.post("/api/write").raise_for_status()
            ctx.defer_cleanup("document", lambda: self.restored.append(ctx.run_id))

        first = self.execute([case("fixed")], "first", entry)
        second = self.execute([case("fixed")], "second", entry)
        self.assertEqual([first.exit_code, second.exit_code], [0, 0])
        self.assertEqual(first.cases[0].target, second.cases[0].target)
        self.assertEqual(first.cases[0].target, self.fixed)
        self.assertEqual(self.restored, ["first", "first", "second", "second"])
        evidence = json.loads((self.reports / "second" / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(evidence["cases"][0]["target"]["database_id"], "ontology_auto")
        self.assertTrue((self.reports / "second" / "summary.md").is_file())

    def test_only_empty_case_calls_provision(self):
        report = self.execute([case("fixed"), case("empty", scope="empty")], "isolated", lambda ctx: None)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(self.calls.count(("provision", "isolated")), 1)
        self.assertEqual(self.calls.count(("release", "ontology_empty_unit")), 1)
        self.assertEqual(report.cases[-1].target, self.empty)

    def test_wrong_target_blocks_before_write(self):
        self.actual_fixed = Target("auto", "ontology_auto", ("other-company",))
        report = self.execute([case("fixed")], "bad-target", lambda ctx: ctx.client.post("/api/write"))
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(self.business_writes, [])

    def test_ingress_503_is_unavailable_but_app_503_is_a_readiness_error(self):
        self.runtime._transport = httpx.MockTransport(lambda request: httpx.Response(
            503, headers={"content-type": "text/html"}, text="Service Temporarily Unavailable",
        ))
        with self.assertRaises(TargetUnavailable):
            self.runtime.verify(self.fixed)
        self.runtime._transport = httpx.MockTransport(lambda request: httpx.Response(503, json={"ready": False}))
        with self.assertRaises(EnvironmentBlocked) as blocked:
            self.runtime.verify(self.fixed)
        self.assertNotIsInstance(blocked.exception, TargetUnavailable)

    def test_restore_failure_blocks_next_run(self):
        def fail_restore():
            raise ValueError("secret-that-must-never-reach-the-report")

        def entry(ctx):
            ctx.client.post("/api/write")
            ctx.defer_cleanup("restore document", fail_restore)

        first = self.execute([case("write", roles=("buyer",))], "broken", entry)
        self.assertEqual(first.exit_code, 2)
        self.assertTrue(self.recovery.is_file())
        writes = list(self.calls)
        second = self.execute([case("write")], "retry", entry)
        self.assertEqual(second.exit_code, 2)
        self.assertEqual(self.calls, writes)
        for path in [self.recovery, self.reports / "broken" / "result.json", self.reports / "broken" / "summary.md"]:
            self.assertNotIn("secret-that-must-never-reach-the-report", path.read_text(encoding="utf-8"))

    def test_client_is_origin_bound_and_credentials_are_role_scoped(self):
        def entry(ctx):
            with self.assertRaisesRegex(ValueError, "origin"):
                ctx.client.post("https://ontology.lvh.me/api/write")
            with self.assertRaisesRegex(ValueError, "buyer"):
                ctx.credentials("buyer")
            self.assertEqual(ctx.credentials().company_id, "supplier")
            ctx.session().post("/api/write")

        report = self.execute([case("fixed", roles=("supplier",))], "scoped", entry)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(self.business_writes, ["/api/login", "/api/write", "/api/logout"])
        self.assertEqual(self.calls[0], ("GET", "ontology-auto.lvh.me", "/api/test-ready"))

    def test_failed_dependency_blocks_dependent_and_assertion_takes_priority(self):
        def entry(ctx):
            if ctx.case_id == "fixture":
                raise AssertionError("fixture mismatch")
            self.fail("Dependent must never enter its case body")

        report = self.execute([case("dependent", requires=("fixture",)), case("fixture")], "failed", entry)
        self.assertEqual(report.exit_code, 1)
        self.assertEqual([item.status for item in report.cases], ["failed", "blocked"])
        self.assertRegex(report.cases[0].error_location, r"^test_runner\.py:[0-9]+$")
        detail = (self.reports / "failed" / "result.json").read_text(encoding="utf-8")
        self.assertNotIn("fixture mismatch", detail)

    def test_wrong_company_role_blocks_before_business_write(self):
        self.login_company_kind = "采购商"

        def entry(ctx):
            ctx.session().post("/api/write")

        report = self.execute([case("fixed", roles=("supplier",))], "role-mismatch", entry)
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(self.business_writes, ["/api/login", "/api/logout"])

    def test_pending_queue_blocks_resource_cleanup(self):
        def pending():
            raise TimeoutError("document job did not reach a terminal state")

        def entry(ctx):
            ctx.defer_cleanup("document", lambda: self.restored.append(ctx.run_id))
            ctx.defer_wait("document job", pending)

        report = self.execute([case("write")], "pending", entry)
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(self.restored, [])
        self.assertTrue(self.recovery.is_file())
        self.assertEqual(report.cases[0].cleanup[0]["status"], "blocked")

    def test_segment_can_run_after_previously_passed_dependency(self):
        chosen = select_cases([case("dependent", requires=("fixture",), roles=("supplier",)), case("fixture")],
                              ids=["dependent"], roles=["supplier"])
        roles = []
        report = run_cases(chosen[-1:], "fixed", runtime=self.runtime, reports_dir=self.reports,
                           recovery_file=self.recovery, run_id="segment", completed={"fixture"},
                           resolve_entry=lambda _: lambda ctx: roles.append(ctx.role))
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(roles, ["supplier"])

    def test_database_rejects_unscoped_dsn_before_connecting(self):
        self.runtime._maintenance = {"auto": {"database": "host=postgres dbname=postgres user=postgres password=synthetic"}}
        with patch("psycopg.connect") as connect:
            with self.assertRaises(EnvironmentBlocked), self.runtime.database(self.fixed):
                self.fail("unscoped database must not enter the case")
            connect.assert_not_called()
        self.assertEqual(self.calls[0], ("GET", "ontology-auto.lvh.me", "/api/test-ready"))

    def test_workspace_probe_limits_collection_mutation_and_keeps_writer_scope(self):
        calls = []
        self.runtime._maintenance = {"auto": {"graph": {
            "supplier": {"workspace": "auto-supplier", "token": "tg_synthetic"},
        }}}

        def handle(request):
            if request.url.host != "trustgraph.lvh.me":
                return self.handle(request)
            body = json.loads(request.content)
            calls.append((request.url.path, body["workspace"]))
            if body.get("operation") == "whoami":
                return httpx.Response(200, json={"user": {"username": "ontology-test-writer-auto-supplier",
                                                        "roles": ["writer"], "enabled": True,
                                                        "default_workspace": "auto-supplier"}})
            return httpx.Response(200, json={"bindings": []})

        self.runtime._transport = httpx.MockTransport(handle)

        def entry(ctx):
            graph = ctx.graph("supplier")
            self.assertTrue(graph.collection_empty("approved"))
            with self.assertRaises(EnvironmentBlocked):
                graph.delete_collection("approved")
            with self.assertRaises(EnvironmentBlocked):
                ctx.graph("buyer")

        report = self.execute([case("scoped", roles=("supplier",))], "graph", entry)
        self.assertEqual(report.exit_code, 0)
        self.assertEqual(calls, [("/api/v1/iam", "auto-supplier"), ("/api/v1/flow/pilot/service/sparql", "auto-supplier")])


class HostRunnerTests(unittest.TestCase):
    def test_deployed_version_is_the_default_until_explicitly_overridden(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(host.application_version(state), "wsl-test-rc")
            env = state / "compose.env"
            env.touch(mode=0o600)
            env.write_text("ONTOLOGY_VERSION=0.1.3\n", encoding="utf-8")
            self.assertEqual(host.application_version(state), "0.1.3")
            with patch.dict("os.environ", ONTOLOGY_VERSION="wsl-test-rc"):
                self.assertEqual(host.application_version(state), "wsl-test-rc")

    def test_chrome_archive_stages_only_a_regular_file(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        location = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = location / "cache" / "chrome.zip"
        build = location / "build"
        build.mkdir()
        self.assertFalse(host.stage_chrome_archive(build, source))
        source.mkdir(parents=True)
        self.assertFalse(host.stage_chrome_archive(build, source))
        source.rmdir()
        source.write_bytes(b"archive fixture")
        self.assertTrue(host.stage_chrome_archive(build, source))
        self.assertEqual((build / "chrome-linux64.zip").read_bytes(), b"archive fixture")

    def test_only_one_existing_exited_service_is_eligible_to_start(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        for code, output, expected in [(0, "48a714a2abef\n", True), (0, "", False),
                                       (0, "48a714a2abef\n91ad92ba978b\n", False), (1, "48a714a2abef\n", False)]:
            with (self.subTest(code=code, output=output),
                  patch.object(host.subprocess, "run", return_value=SimpleNamespace(returncode=code, stdout=output)) as run):
                self.assertEqual(host.is_stopped(["docker", "compose"], "auto-api", {}), expected)
                self.assertEqual(run.call_args.args[0], [
                    "docker", "compose", "ps", "--all", "--status", "exited", "--quiet", "auto-api",
                ])

    def test_fixed_run_refuses_missing_steady_setup_without_resync(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ca = state / "ca.pem"
        ca.touch()
        report = RunReport("run", "fixed", [])
        chosen = select_cases([case("fixed")])
        with (patch.dict("os.environ", ONTOLOGY_TEST_CA_FILE=str(ca)),
              patch("os.getuid", return_value=1000, create=True), patch("os.getgid", return_value=1000, create=True),
              patch.object(host, "bootstrap", return_value=2) as bootstrap, patch.object(host, "stage_image")):
            host.execute(chosen, host.parse_args(["run"]), [], state, state / "reports", report)
        self.assertEqual(report.exit_code, 2)
        self.assertEqual(bootstrap.call_count, 0)

    def test_container_crash_preserves_and_reports_case_recovery(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ca = state / "ca.pem"
        ca.touch()
        (state / "auto").mkdir()
        auto = SimpleNamespace(database="ontology_auto", companies=[SimpleNamespace(workspace="auto-buyer")])
        host.write_json(state / "auto" / "ready.json", {
            "lane": "auto", "database_id": "ontology_auto", "workspace_ids": ["auto-buyer"],
        })
        (state / "auto" / "mode").write_text("fixed\n", encoding="utf-8")
        (state / "auto.env").write_text(
            "ONTOLOGY_TEST_DATABASE=ontology_auto\nONTOLOGY_TEST_DB_USER=ontology_auto\n", encoding="utf-8",
        )
        (state / "auto.env").chmod(0o600)
        pending = state / "runner-recovery" / "cases" / "blocked.json"

        def operation(*arguments, **_):
            if "--segment" in arguments:
                host.write_json(pending, {"run_id": "run", "case_id": "routing"})
                return 139
            return 0

        report = RunReport("run", "fixed", [])
        with (patch.dict("os.environ", ONTOLOGY_TEST_CA_FILE=str(ca)),
              patch("os.getuid", return_value=1000, create=True), patch("os.getgid", return_value=1000, create=True),
              patch.object(host, "load_config", return_value=SimpleNamespace(auto=auto)),
              patch.object(host, "operation", side_effect=operation), patch.object(host, "stage_image")):
            host.execute(select_cases([case("routing", roles=())]), host.parse_args(["run"]), [],
                         state, state / "reports", report)
        self.assertEqual(report.cases[0].error_type, "RunnerContainerExit139")
        self.assertTrue(report.cases[0].recovery_required and pending.is_file())

    def test_empty_teardown_requires_each_owned_workspace_exactly_once(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        allocation = "scratch"
        prefix = f"empty-{sha256(allocation.encode()).hexdigest()[:12]}"
        workspace = {"workspaceId": f"{prefix}-buyer", "collections_removed": [],
                     "workspace_disabled": True, "physical_purge_verified": False}
        for workspaces in ([workspace], [workspace, workspace]):
            with self.subTest(workspaces=workspaces):
                host.write_json(state / f"empty-cleanup-{allocation}.json", {
                    "run_id": allocation, "database_id": f"ontology_empty_{allocation}",
                    "database_dropped": True, "role_dropped": True, "workspaces": workspaces,
                })
                with self.assertRaises(EnvironmentBlocked):
                    host.teardown_transcript(state, allocation)

    def test_empty_teardown_accepts_verified_absence_only_before_successful_start(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        allocation = "scratch"
        prefix = f"empty-{sha256(allocation.encode()).hexdigest()[:12]}"
        disabled = {"workspaceId": f"{prefix}-buyer", "collections_removed": [],
                    "workspace_disabled": True, "physical_purge_verified": False}
        output = state / f"empty-cleanup-{allocation}.json"
        base = {"run_id": allocation, "database_id": f"ontology_empty_{allocation}",
                "database_dropped": True, "role_dropped": True, "workspaces": [disabled]}
        host.write_json(output, {**base, "verified_absent_workspaces": [f"{prefix}-supplier"]})
        evidence = host.teardown_transcript(state, allocation, startup_ready=False)
        self.assertEqual(evidence["verified_absent_workspaces"], [f"{prefix}-supplier"])
        with self.assertRaises(EnvironmentBlocked):
            host.teardown_transcript(state, allocation, startup_ready=True)
        host.write_json(output, {**base, "verified_absent_workspaces": [f"{prefix}-buyer", f"{prefix}-supplier"]})
        with self.assertRaises(EnvironmentBlocked):
            host.teardown_transcript(state, allocation, startup_ready=False)

    def test_launcher_inherits_the_project_lock_file_descriptor(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        with patch.object(host, "operation", return_value=0) as operation:
            host.bootstrap("up", "auto", "--mode", "fixed", env={"ONTOLOGY_PARENT_LOCK_FD": "9"})
        self.assertEqual(operation.call_args.kwargs.get("pass_fds"), (9,))

    def test_failed_live_transition_blocks_if_fixed_mode_cannot_be_proven(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (state / "auto").mkdir()
        ca = state / "ca.pem"
        ca.touch()
        (state / "live-auto.toml").touch()
        auto = SimpleNamespace(database="ontology_auto", companies=[SimpleNamespace(workspace="auto-buyer")])
        host.write_json(state / "auto" / "ready.json", {
            "lane": "auto", "database_id": "ontology_auto", "workspace_ids": ["auto-buyer"],
        })
        mode = state / "auto" / "mode"
        mode.write_text("fixed\n", encoding="utf-8")
        (state / "auto.env").write_text(
            "ONTOLOGY_TEST_DATABASE=ontology_auto\nONTOLOGY_TEST_DB_USER=ontology_auto\n", encoding="utf-8",
        )
        (state / "auto.env").chmod(0o600)
        changes = []

        def bootstrap(*arguments, **_):
            changes.append(arguments[-1])
            if arguments[-1] == "live":
                mode.unlink()
                return 2
            return 0

        report = RunReport("run", "live", [])
        selected = select_cases([case("live", mode="live")], mode="live")
        with (patch.dict("os.environ", ONTOLOGY_TEST_CA_FILE=str(ca)),
              patch("os.getuid", return_value=1000, create=True), patch("os.getgid", return_value=1000, create=True),
              patch.object(host, "load_config", return_value=SimpleNamespace(auto=auto)),
              patch.object(host, "bootstrap", side_effect=bootstrap), patch.object(host, "operation", return_value=0),
              patch.object(host, "stage_image")):
            host.execute(selected, host.parse_args(["run", "--mode", "live"]), [], state, state / "reports", report)

        self.assertEqual(changes, ["live", "fixed"])
        self.assertEqual(report.exit_code, 2)
        self.assertTrue(report.cases[0].recovery_required)
        self.assertTrue((state / "runner-recovery" / "host-blocked.json").is_file())

    def test_auto_fixture_projection_contains_only_the_generated_fixture_manifest(self):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        auto = state / "auto"
        auto.mkdir()
        private = state / "private"
        private.mkdir()
        config = SimpleNamespace(database="ontology_auto", companies=[SimpleNamespace(workspace="auto-buyer")])
        host.write_json(auto / "ready.json", {"lane": "auto", "database_id": "ontology_auto", "workspace_ids": ["auto-buyer"]})
        (auto / "mode").write_text("fixed\n", encoding="utf-8")
        fixture = {"version": 1, "companies": {"buyer-primary": {"company_id": "auto-buyer"}}}
        host.write_json(auto / "fixtures.json", {**fixture, "unexpected": "unrelated"})
        chosen, = select_cases([case("smoke", roles=())])
        with patch.object(host, "load_config", return_value=SimpleNamespace(auto=config)):
            host.project_scope(state, chosen, "fixed", None, private)
        self.assertEqual(host.read_json(private / "fixtures.json"), fixture)
        self.assertEqual(host.read_json(private / "credentials.json"), {"auto": {}})

    def test_empty_segments_are_allocated_cleaned_and_merged_independently(self):
        self.check_empty_segments(browser_cache=False)

    def test_browser_segments_reuse_only_the_matching_local_runtime_image(self):
        self.check_empty_segments(browser_cache=True)

    def check_empty_segments(self, *, browser_cache):
        host = import_module("deploy.ontology-wsl.ontology_tests_host")
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        owner = state / "empty" / "run-id"
        owner.parent.mkdir()
        reports = state / "mock-reports"
        ca = state / "synthetic-ca.pem"
        ca.touch()
        allocations = []

        def workspaces(allocation):
            prefix = f"empty-{sha256(allocation.encode()).hexdigest()[:12]}"
            return (f"{prefix}-buyer", f"{prefix}-supplier")

        def bootstrap(action, lane, flag, allocation, **_):
            self.assertEqual(lane, "empty")
            if action == "up":
                self.assertFalse(owner.exists())
                owner.write_text(allocation, encoding="utf-8")
                allocations.append(allocation)
            else:
                self.assertEqual(owner.read_text(encoding="utf-8"), allocation)
                owner.unlink()
                host.write_json(state / f"empty-cleanup-{allocation}.json", {
                    "run_id": allocation, "database_id": f"ontology_empty_{allocation}",
                    "database_dropped": True, "role_dropped": True,
                    "workspaces": [{"workspaceId": workspace, "collections_removed": ["approved"],
                                    "workspace_disabled": True, "physical_purge_verified": False}
                                   for workspace in workspaces(allocation)],
                })
            return 0

        selected = select_cases([case("first", scope="empty"),
                                 replace(case("second", scope="empty", requires=("first",)), tags=("browser",))])
        image_builds = []
        inspected = []
        browser_runtime = "yunhezhiyuan-ontology-browser-deps:0.1.3"

        def docker(*arguments, env):
            if arguments[:3] == ("docker", "image", "inspect"):
                inspected.append(arguments[3:])
                return 0 if browser_cache else 1
            image = env.get("ONTOLOGY_RUNNER_BUILD_TARGET"), env.get("ONTOLOGY_RUNNER_IMAGE_SUFFIX")
            if "build" in arguments:
                image_builds.append((*image, env.get("ONTOLOGY_BROWSER_RUNTIME")))
                return 0
            item = next(item for item in selected if item.case.id == arguments[arguments.index("--segment") + 1])
            self.assertEqual(image, ("browser", "-browser") if item.case.id == "second" else ("api", ""))
            path = Path(env["ONTOLOGY_RUNNER_REPORT_DIR"]) / "outer"
            path.mkdir()
            allocation = allocations[-1]
            result = host.blocked(item, None)
            result.status = "passed"
            result.target = Target("empty", f"ontology_empty_{allocation}", workspaces(allocation))
            RunReport("outer", "fixed", [result]).write(path)
            return 0

        report = RunReport("outer", "fixed", [])
        with (patch.dict("os.environ", ONTOLOGY_TEST_CA_FILE=str(ca)),
              patch("os.getuid", return_value=1000, create=True), patch("os.getgid", return_value=1000, create=True),
              patch.object(host, "bootstrap", side_effect=bootstrap), patch.object(host, "operation", side_effect=docker),
              patch.object(host, "project_scope"), patch.object(host, "stage_image"),
              patch.object(host, "stage_chrome_archive", return_value=True) as stage_chrome):
            host.execute(selected, host.parse_args(["run"]), [], state, reports, report, version="0.1.3")

        self.assertEqual(report.exit_code, 0)
        self.assertEqual(inspected, [(browser_runtime,)])
        self.assertEqual(image_builds, [("api", "", "browser-deps"),
                                       ("browser", "-browser", browser_runtime if browser_cache else "browser-deps")])
        self.assertEqual(stage_chrome.call_count, 0 if browser_cache else 1)
        self.assertEqual(len(set(allocations)), 2)
        self.assertEqual([result.allocation_id for result in report.cases], allocations)
        self.assertEqual([result.temporary_cleanup["database_dropped"] for result in report.cases], [True, True])
        self.assertFalse(owner.exists())
