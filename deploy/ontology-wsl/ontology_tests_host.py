"""Own the WSL-side lifecycle. The test process receives only the current HTTPS scope."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shutil import copyfile, copyfileobj
from stat import S_ISREG
import subprocess
import sys
from tempfile import TemporaryDirectory
import tomllib
from uuid import uuid4


DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent.parent
CHROME_ARCHIVE = Path("/mnt/d/Code/deploy/local-deploy/.build/ontology-browser-cache/chrome-158.0.8127.36-linux64.zip")
sys.path.insert(0, str(ROOT))

from backend.test_env_config import _private_text, load_config
from tests.ontology.runner import CaseResult, ID, RunReport, load_cases, parse_args, select_from_args
from tests.ontology.runtime import EnvironmentBlocked, Target


def write_json(path, value):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def application_version(state):
    if version := os.getenv("ONTOLOGY_VERSION"):
        return version
    compose_env = state / "compose.env"
    if compose_env.exists():
        for line in reversed(_private_text(compose_env, "Compose 运行配置", {0o600}).splitlines()):
            if line.startswith("ONTOLOGY_VERSION="):
                version = line.removeprefix("ONTOLOGY_VERSION=")
                if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", version):
                    raise ValueError("Compose 运行配置中的镜像版本无效")
                return version
    return "wsl-test-rc"


def owned_target(state, config, lane, mode, allocation=None):
    lane_state = state / lane
    marker = read_json(lane_state / "ready.json")
    if marker.get("lane") != lane or (lane_state / "mode").read_text(encoding="utf-8").strip() != mode:
        raise EnvironmentBlocked("lane scope or model mode mismatch")
    target = Target(lane, marker["database_id"], tuple(marker["workspace_ids"]))
    target.validate("empty" if allocation else "fixed")
    workspace_ids = tuple(sorted(company.workspace for company in config.companies))
    database = config.database
    if allocation:
        prefix = empty_prefix(allocation)
        workspace_ids = (f"{prefix}-buyer", f"{prefix}-supplier")
        database = f"ontology_empty_{allocation}"
    if target.database_id != database or target.workspace_ids != workspace_ids:
        raise EnvironmentBlocked("ready marker differs from the owned scope")
    return {"lane": lane, "database_id": target.database_id, "workspace_ids": target.workspace_ids}


def empty_prefix(allocation):
    return f"empty-{sha256(allocation.encode()).hexdigest()[:12]}"


def project_scope(state, item, mode, allocation, private):
    config = load_config(state / "test-config.toml").auto
    lane = "empty" if allocation else "auto"
    lane_state = state / lane
    marker = owned_target(state, config, lane, mode, allocation)
    projected_fixtures = private / "fixtures.json"
    projected_fixtures.unlink(missing_ok=True)
    if not allocation and (source := lane_state / "fixtures.json").is_file():
        fixtures = json.loads(_private_text(source, "合成夹具清单", {0o600}))
        write_json(projected_fixtures, {"version": fixtures["version"], "companies": fixtures["companies"]})

    def identity(admin, company_id=None):
        return {"username": admin.username, "password": admin.password, "company_id": company_id}

    def empty_identity(role):
        password = _private_text(lane_state / f"{role}-password", "空环境测试密码", {0o600}).removesuffix("\n")
        if role == "platform":
            return {"username": "empty-admin", "password": password, "company_id": None}
        return {"username": f"empty-{role}-admin", "password": password, "company_id": f"empty-{role}"}

    roles = set(item.roles) | set(item.case.supporting_roles)
    credentials = {}
    if "platform" in roles:
        credentials["platform"] = {"default": empty_identity("platform") if allocation else identity(config.platform_admin)}
    for role in roles & {"buyer", "supplier"}:
        companies = [company for company in config.companies if company.kind == role]
        if not companies:
            raise EnvironmentBlocked("case role unavailable in private scope")
        if allocation:
            credentials[role] = {"default": empty_identity(role)}
            continue
        aliases = {admin.username: identity(admin, company.id) for company in companies for admin in company.admins}
        aliases["default"] = identity(companies[0].admins[0], companies[0].id)
        if len(companies) > 1:
            aliases["peer"] = identity(companies[1].admins[0], companies[1].id)
        if rotation := aliases.get(f"auto-{role}-rotation"):
            aliases["rotation"] = rotation
        credentials[role] = aliases
    write_json(private / "target.json", {"mode": mode, lane: marker})
    write_json(private / "credentials.json", {lane: credentials})
    maintenance = {}
    if item.case.maintenance:
        runtime = dict(line.split("=", 1) for line in _private_text(state / f"{lane}.env", "运行配置", {0o600})
                       .splitlines() if line and not line.startswith("#"))
        if "database" in item.case.maintenance:
            maintenance["database"] = runtime["DATABASE_URL"]
        if "graph" in item.case.maintenance:
            if allocation:
                prefix = empty_prefix(allocation)
                companies = {f"empty-{role}": (f"{prefix}-{role}", False) for role in roles & {"buyer", "supplier"}}
            else:
                companies = {company.id: (company.workspace, False) for company in config.companies
                             if company.kind in roles}
                if item.case.id == "template.onboard":
                    fixture = ROOT / "tests" / "ontology" / "fixtures" / "manifest.toml"
                    onboarding = tomllib.loads(fixture.read_text(encoding="utf-8"))["onboarding"]
                    companies.update({f"auto-{row['company_suffix']}": (f"auto-{row['company_suffix']}", True)
                                      for kind, row in onboarding.items() if kind in roles})
            graph = {}
            for company, (workspace, mutable) in companies.items():
                key = "TRUSTGRAPH_" if company == "buyer" else f"TRUSTGRAPH_{company.replace('-', '_').upper()}_"
                if runtime[key + "WORKSPACE"] != workspace:
                    raise EnvironmentBlocked("Workspace runtime binding differs from its owned scope")
                graph[company] = {"workspace": workspace, "token": runtime[key + "TOKEN"], "mutable": mutable}
            maintenance["graph"] = graph
    write_json(private / "maintenance.json", {lane: maintenance})


def stage_image(build):
    tests = build / "tests"
    ontology = tests / "ontology"
    fixtures = ontology / "fixtures"
    fixtures.mkdir(parents=True)
    source = ROOT / "tests"
    copyfile(DEPLOY / "test-runner.Dockerfile", build / "test-runner.Dockerfile")
    copyfile(source / "__init__.py", tests / "__init__.py")
    for pattern in ("*.py", "cases.toml"):
        for path in (source / "ontology").glob(pattern):
            copyfile(path, ontology / path.name)
    for extension in ("pdf", "owl", "ttl", "toml"):
        for path in (source / "ontology" / "fixtures").glob(f"*.{extension}"):
            copyfile(path, fixtures / path.name)
    backend = build / "backend"
    backend.mkdir()
    for name in ("test_env_init.py", "test_env_state.sql", "trustgraph_client.py"):
        copyfile(ROOT / "backend" / name, backend / name)


def stage_chrome_archive(build, source):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(source, flags)
    except OSError:
        return False
    try:
        if not S_ISREG(os.fstat(fd).st_mode):
            return False
        with os.fdopen(fd, "rb", closefd=False) as archive, (build / "chrome-linux64.zip").open("wb") as output:
            copyfileobj(archive, output)
    finally:
        os.close(fd)
    return True


def compose_command(state):
    files = ["compose.yaml", "trustgraph.compose.yaml", "compose.lanes.yaml", "compose.models.yaml", "compose.runner.yaml"]
    return ["docker", "compose", "--env-file", str(state / "compose.env"), "-p", "yunhezhiyuan-ontology",
            *(argument for filename in files for argument in ("-f", filename)),
            "--profile", "runner", "--profile", "automation", "--profile", "application"]


def blocked(item, marker):
    case = item.case
    return CaseResult(case.id, item.roles, case.supporting_roles, case.scope, case.success, case.requires,
                      error_type=marker)


def result_from_segment(path, item, run_id, mode):
    report = read_json(path / run_id / "result.json")
    row, = report["cases"]
    if report["run_id"] != run_id or report["mode"] != mode or row["id"] != item.case.id:
        raise EnvironmentBlocked("inconsistent runner segment report")
    if target := row.get("target"):
        row["target"] = Target(target["lane"], target["database_id"], tuple(target["workspace_ids"]))
    row["segment"] = f"cases/{item.case.id}/{run_id}/"
    return CaseResult(**row)


def teardown_transcript(state, allocation, *, startup_ready=True):
    record = read_json(state / f"empty-cleanup-{allocation}.json")
    database = f"ontology_empty_{allocation}"
    prefix = empty_prefix(allocation)
    expected = {f"{prefix}-{role}" for role in ("buyer", "supplier")}
    workspaces = record["workspaces"]
    absent = record.get("verified_absent_workspaces", [])
    if not isinstance(absent, list) or (startup_ready and absent):
        raise EnvironmentBlocked("successful empty startup requires proof that both Workspaces were disabled")
    reported = [row["workspaceId"] for row in workspaces] + absent
    if (record["run_id"] != allocation or record["database_id"] != database
            or record["database_dropped"] is not True or record["role_dropped"] is not True
            or len(reported) != len(expected) or set(reported) != expected
            or any(row["workspace_disabled"] is not True or row["physical_purge_verified"] is not False
                   for row in workspaces)):
        raise EnvironmentBlocked("empty teardown evidence does not match the allocation")
    return {"run_id": allocation, "database_id": database, "database_dropped": True, "role_dropped": True,
            "verified_absent_workspaces": absent,
            "workspaces": [{key: row[key] for key in ("workspaceId", "collections_removed", "workspace_disabled",
                                                     "physical_purge_verified")} for row in workspaces]}


def operation(*arguments, env=None, pass_fds=()):
    return subprocess.run(arguments, cwd=DEPLOY, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, pass_fds=pass_fds).returncode


def is_stopped(command, service, env):
    result = subprocess.run([*command, "ps", "--all", "--status", "exited", "--quiet", service], cwd=DEPLOY, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    return result.returncode == 0 and bool(re.fullmatch(r"[0-9a-f]{12,64}", result.stdout.strip()))


def bootstrap(*args, env=None):
    return operation("bash", "./ontology-wsl", *args, env=env, pass_fds=(9,))


def restore(result, resource, success, *, status="restored"):
    result.cleanup.append({"resource": resource, "status": status if success else "blocked"})
    if not success:
        result.recovery_required = True
        result.phase = "restore"
        if result.status != "failed":
            result.status = "blocked"


def execute(selected, args, filters, state, directory, report, *, version=None):
    recovery = state / "runner-recovery"
    recovery.mkdir(mode=0o700, exist_ok=True)
    case_recovery = recovery / "cases"
    case_recovery.mkdir(mode=0o700, exist_ok=True)
    host_marker = recovery / "host-blocked.json"
    case_marker = case_recovery / "blocked.json"
    used = {item.case.scope for item in selected}
    cases = report.cases
    if host_marker.exists() or case_marker.exists():
        cases.extend(blocked(item, "RecoveryRequired") for item in selected)
        return

    ca = Path(os.getenv("ONTOLOGY_TEST_CA_FILE") or
              Path(os.getenv("ONTOLOGY_TLS_DIR") or Path.home() / "yunhezhiyuan/certs") / "local-ca.pem").resolve()
    if not ca.is_file():
        cases.extend(blocked(item, "LocalCAUnavailable") for item in selected)
        return

    env = {**os.environ, "ONTOLOGY_RUNNER_USER": f"{os.getuid()}:{os.getgid()}",
           "ONTOLOGY_RUNNER_CA": str(ca), "ONTOLOGY_RUNNER_RECOVERY_DIR": str(case_recovery),
           "ONTOLOGY_RUNNER_BUILD_TARGET": "api", "ONTOLOGY_RUNNER_IMAGE_SUFFIX": "",
           "ONTOLOGY_BROWSER_RUNTIME": "browser-deps",
           "ONTOLOGY_VERSION": version or application_version(state)}
    command = compose_command(state)
    runner = [*command, "run", "--rm", "--no-deps", "--pull", "never", "-T", "test-runner"]
    live = args.mode == "live"
    auto_problem = None
    built = set()
    passed = set()

    with TemporaryDirectory(prefix=".runner-", dir=state) as pending:
        temp = Path(pending)
        build = temp / "build"
        private = temp / "input"
        private.mkdir(mode=0o700)
        stage_image(build)
        env.update(ONTOLOGY_RUNNER_BUILD_DIR=str(build), ONTOLOGY_RUNNER_INPUT_DIR=str(private),
                   ONTOLOGY_RUNNER_REPORT_DIR=str(directory))
        chrome_staged = False

        def ensure_image(run_env):
            nonlocal chrome_staged
            target = run_env["ONTOLOGY_RUNNER_BUILD_TARGET"]
            if target in built:
                return None
            if target == "browser":
                runtime = f"yunhezhiyuan-ontology-browser-deps:{run_env['ONTOLOGY_VERSION']}"
                if operation("docker", "image", "inspect", runtime, env=run_env) == 0:
                    run_env["ONTOLOGY_BROWSER_RUNTIME"] = runtime
                elif not chrome_staged:
                    archive = Path(os.getenv("ONTOLOGY_TEST_CHROME_ARCHIVE") or CHROME_ARCHIVE).expanduser()
                    chrome_staged = stage_chrome_archive(build, archive)
                    if not chrome_staged:
                        return "ChromeArchiveUnavailable"
            if operation(*command, "build", "test-runner", env=run_env):
                return "RunnerImageBuildFailed"
            built.add(target)
            return None

        def verify_auto(mode, *, restart_stopped=False):
            config = load_config(state / "test-config.toml").auto
            target = owned_target(state, config, "auto", mode)
            runtime_env = _private_text(state / "auto.env", "自动化启动配置", {0o600})
            runtime = dict(line.split("=", 1) for line in runtime_env.splitlines()
                           if line and not line.startswith("#"))
            if (runtime.get("ONTOLOGY_TEST_DATABASE") != target["database_id"]
                    or runtime.get("ONTOLOGY_TEST_DB_USER") != target["database_id"]):
                raise EnvironmentBlocked("existing app runtime is outside the verified database scope")
            write_json(private / "target.json", {"mode": mode, "auto": target})
            if image_problem := ensure_image(env):
                return image_problem
            probe = [*runner, "verify", "--mode", mode, "--target-file", "/run/ontology-test-input/target.json",
                     "--ca-file", "/run/ontology-test-ca.pem"]
            status = operation(*probe, env=env)
            if status == 3 and restart_stopped:
                stopped = [service for service in ("ingress", "auto-api") if is_stopped(command, service, env)]
                if stopped:
                    if operation(*command, "start", "--wait", "--wait-timeout", "150", *stopped, env=env):
                        return "ExistingAutoApiStartFailed"
                    status = operation(*probe, env=env)
            if status:
                return "FixedTargetVerificationFailed" if mode == "fixed" else "LiveTargetVerificationFailed"
            if restart_stopped and operation(*command, "start", "--wait", "--wait-timeout", "150", "auto-worker", env=env):
                return "ExistingAutoWorkerStartFailed"
            return None

        try:
            if "fixed" in used:
                if live and not (state / "live-auto.toml").is_file():
                    auto_problem = "LiveConfigUnavailable"
                else:
                    try:
                        auto_problem = verify_auto("fixed", restart_stopped=True)
                    except (EnvironmentBlocked, OSError, ValueError, TypeError, KeyError):
                        auto_problem = "FixedAutoScopeUnprepared"
                if live and not auto_problem:
                    write_json(host_marker, {"run_id": report.run_id, "scope": "live"})
                    if bootstrap("up", "auto", "--mode", "live", env=env):
                        auto_problem = "LiveModePreparationFailed"
                    else:
                        try:
                            auto_problem = verify_auto("live")
                        except (EnvironmentBlocked, OSError, ValueError, TypeError, KeyError):
                            auto_problem = "LiveTargetVerificationFailed"
            for item in selected:
                case = item.case
                result = blocked(item, "TargetPreparationFailed")
                cases.append(result)
                if case_marker.exists() or (host_marker.exists() and not live):
                    result.error_type = "RecoveryRequired"
                    continue
                if not set(case.requires) <= passed:
                    result.error_type = "DependencyUnmet"
                    continue
                if case.scope == "fixed" and auto_problem:
                    result.error_type = auto_problem
                    continue
                if live and case.scope == "empty":
                    result.error_type = "UnsupportedEmptyLiveScope"
                    continue
                allocation = uuid4().hex if case.scope == "empty" else None
                owner = state / "empty" / "run-id"
                if allocation and owner.exists():
                    result.error_type = "EmptyScopeAlreadyOwned"
                    continue
                if allocation:
                    result.allocation_id = allocation
                    write_json(host_marker, {"run_id": report.run_id, "case_id": case.id, "allocation": allocation})
                startup_ready = False
                try:
                    if allocation:
                        startup_ready = bootstrap("up", "empty", "--run-id", allocation, env=env) == 0
                        if not startup_ready:
                            continue
                    project_scope(state, item, args.mode, allocation, private)
                    segment = directory / "cases" / case.id
                    segment.mkdir(parents=True)
                    run_env = {**env, "ONTOLOGY_RUNNER_REPORT_DIR": str(segment)}
                    if "browser" in case.tags:
                        run_env.update(ONTOLOGY_RUNNER_BUILD_TARGET="browser", ONTOLOGY_RUNNER_IMAGE_SUFFIX="-browser")
                    if image_problem := ensure_image(run_env):
                        result.error_type = image_problem
                        continue
                    dependencies = [value for key in case.requires for value in ("--completed-case", key)]
                    code = operation(*runner, "run", *filters, "--segment", case.id, *dependencies, "--run-id", report.run_id,
                                     "--reports", "/reports", "--ca-file", "/run/ontology-test-ca.pem",
                                     "--target-file", "/run/ontology-test-input/target.json",
                                     "--credentials-file", "/run/ontology-test-input/credentials.json",
                                     "--maintenance-file", "/run/ontology-test-input/maintenance.json",
                                     "--recovery-file", "/run/ontology-test-recovery/blocked.json", env=run_env)
                    if (segment / report.run_id / "result.json").is_file():
                        result = result_from_segment(segment, item, report.run_id, args.mode)
                        result.allocation_id = allocation
                        cases[-1] = result
                    else:
                        result.error_type = f"RunnerContainerExit{code}"
                        if case_marker.exists():
                            restore(result, "case recovery marker", False)
                except (EnvironmentBlocked, OSError, ValueError, KeyError, TypeError) as exc:
                    result.error_type = type(exc).__name__
                finally:
                    if allocation:
                        owned = owner.is_file() and owner.read_text(encoding="utf-8").strip() == allocation
                        if case_marker.exists() or (owner.exists() and not owned):
                            restore(result, "empty allocation", False)
                        elif owned:
                            cleaned = bootstrap("down", "empty", "--run-id", allocation, env=env) == 0
                            if cleaned:
                                try:
                                    result.temporary_cleanup = teardown_transcript(state, allocation, startup_ready=startup_ready)
                                except (EnvironmentBlocked, OSError, ValueError, KeyError, TypeError):
                                    cleaned = False
                            restore(result, "empty allocation", cleaned, status="scoped cleanup completed")
                            if cleaned:
                                host_marker.unlink()
                        else:
                            host_marker.unlink()
                if result.status == "passed":
                    passed.add(case.id)
        finally:
            if live and host_marker.exists():
                restored = False
                if not case_marker.exists():
                    try:
                        if bootstrap("up", "auto", "--mode", "fixed", env=env) == 0:
                            restored = verify_auto("fixed") is None
                    except (EnvironmentBlocked, OSError, ValueError, TypeError, KeyError):
                        pass
                if cases:
                    restore(cases[-1], "fixed model mode", restored)
                if restored:
                    host_marker.unlink()


def main(argv):
    args = parse_args(["run", *argv])
    try:
        if any((args.target_file, args.credentials_file, args.ca_file, args.recovery_file, args.segment,
                args.completed_case, args.maintenance_file)):
            raise ValueError("运行目标输入由本机测试入口管理")
        selected = select_from_args(load_cases(), args)
        run_id = args.run_id or uuid4().hex
        if not ID.fullmatch(run_id):
            raise ValueError("无效运行 ID")
        state = Path(os.environ["ONTOLOGY_TEST_STATE_DIR"])
        version = application_version(state)
        reports = args.reports.resolve()
        if state == reports or state in reports.parents or reports in state.parents:
            raise ValueError("报告目录必须与本地私有状态隔离")
        directory = reports / run_id
        directory.mkdir(parents=True)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(f"环境阻塞：{str(exc) if isinstance(exc, ValueError) else type(exc).__name__}", file=sys.stderr)
        return 2
    image = f"yunhezhiyuan-ontology-backend:{version}"
    report = RunReport(run_id, args.mode, [], application_image=image)
    try:
        execute(selected, args, argv, state, directory, report, version=version)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        finished = {result.id for result in report.cases}
        report.cases.extend(blocked(item, type(exc).__name__) for item in selected if item.case.id not in finished)
    report.write(directory)
    print(directory / "result.json")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
