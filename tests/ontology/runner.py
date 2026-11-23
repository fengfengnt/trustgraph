import argparse
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
import graphlib
from importlib import import_module
import json
import os
from pathlib import Path
import re
import stat
import sys
from time import monotonic
import tomllib
from traceback import walk_tb
from uuid import uuid4

from .runtime import CaseContext, Credential, EnvironmentBlocked, Target, TargetRuntime, TargetUnavailable


CATALOG = Path(__file__).with_name("cases.toml")
MODES = {"fixed", "live"}
ROLES = {"buyer", "supplier", "platform"}
ID = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class Case:
    id: str
    tags: tuple[str, ...]
    roles: tuple[str, ...]
    mode: str
    scope: str
    requires: tuple[str, ...]
    entry: str
    success: str
    title: str = ""
    supporting_roles: tuple[str, ...] = ()
    maintenance: tuple[str, ...] = ()


@dataclass(frozen=True)
class SelectedCase:
    case: Case
    roles: tuple[str, ...]


def _catalog_order(cases):
    by_id = {}
    for case in cases:
        if not ID.fullmatch(case.id) or case.id in by_id:
            raise ValueError(f"invalid or duplicate case ID {case.id!r}")
        if case.mode not in MODES or case.scope not in {"fixed", "empty"}:
            raise ValueError(f"invalid mode or scope for {case.id}")
        if set(case.roles + case.supporting_roles) - ROLES:
            raise ValueError(f"invalid role for {case.id}")
        if set(case.maintenance) - {"database", "graph"}:
            raise ValueError(f"invalid maintenance scope for {case.id}")
        if not re.fullmatch(r"tests\.ontology(?:\.[A-Za-z_]\w*)+:[A-Za-z_]\w*", case.entry):
            raise ValueError(f"invalid entry point for {case.id}")
        by_id[case.id] = case
    for case in by_id.values():
        for dependency in case.requires:
            if dependency not in by_id:
                raise ValueError(f"case {case.id} requires unknown case {dependency}")
    try:
        sorter = graphlib.TopologicalSorter({case.id: case.requires for case in by_id.values()})
        order = list(sorter.static_order())
    except graphlib.CycleError as exc:
        raise ValueError(f"case dependency cycle: {' -> '.join(exc.args[1])}") from exc
    return by_id, order


def load_cases(path=CATALOG):
    with Path(path).open("rb") as file:
        rows = tomllib.load(file)["case"]
    cases = []
    for row in rows:
        for key in ("tags", "roles", "requires", "supporting_roles", "maintenance"):
            values = row.get(key, [])
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                raise ValueError(f"invalid case catalog field {key}")
            if len(values) != len(set(values)):
                raise ValueError(f"duplicate item in case catalog field {key}")
            row[key] = tuple(values)
        if any(not isinstance(row.get(key), str) or not row[key] for key in ("id", "mode", "scope", "entry", "success")):
            raise ValueError("missing or invalid case catalog text field")
        cases.append(Case(**row))
    _catalog_order(cases)
    return cases


def select_cases(cases, *, ids=(), tags=(), roles=(), mode="fixed") -> list[SelectedCase]:
    by_id, order = _catalog_order(cases)
    ids, tags, roles = set(ids), set(tags), set(roles)
    if mode not in MODES or roles - ROLES:
        raise ValueError("invalid mode or role filter")
    if unknown := ids - by_id.keys():
        raise ValueError(f"unknown case IDs: {', '.join(sorted(unknown))}")

    def matching_roles(case):
        return tuple(role for role in case.roles if not roles or role in roles)

    roots = [case for case in by_id.values() if (
        case.id in ids or (not ids and case.mode == mode
                            and (not tags or tags.intersection(case.tags))
                            and (not roles or matching_roles(case)))
    )]
    if not roots:
        raise ValueError("no matching ontology test cases")
    selected = {}

    def include(case):
        if case.id in selected:
            return
        if case.mode != mode:
            raise ValueError(f"case {case.id} requires mode {case.mode}")
        effective = matching_roles(case)
        if roles and case.roles and not effective:
            raise ValueError(f"case {case.id} does not support the selected roles")
        if case.id in ids and tags and not tags.intersection(case.tags):
            raise ValueError(f"case {case.id} does not match the selected tags")
        selected[case.id] = SelectedCase(case, effective)
        for dependency in case.requires:
            include(by_id[dependency])

    for root in roots:
        include(root)
    return [selected[case_id] for case_id in order if case_id in selected]


@dataclass
class CaseResult:
    id: str
    roles: tuple[str, ...]
    supporting_roles: tuple[str, ...]
    scope: str
    success: str
    requires: tuple[str, ...]
    status: str = "blocked"
    phase: str = "prepare"
    duration_seconds: float = 0
    error_type: str | None = None
    error_location: str | None = None
    target: Target | None = None
    allocated: bool = False
    recovery_required: bool = False
    cleanup: list[dict[str, str]] = field(default_factory=list)
    segment: str | None = None
    allocation_id: str | None = None
    temporary_cleanup: dict | None = None


@dataclass
class RunReport:
    run_id: str
    mode: str
    cases: list[CaseResult]
    application_image: str | None = None

    @property
    def exit_code(self):
        if any(case.status == "failed" for case in self.cases):
            return 1
        return 2 if not self.cases or any(case.status == "blocked" for case in self.cases) else 0

    def write(self, directory):
        (directory / "result.json").write_text(
            json.dumps({**asdict(self), "exit_code": self.exit_code}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        lines = [f"# 本体验收 {self.run_id}", "", f"模型模式 `{self.mode}`，退出码 `{self.exit_code}`。", ""]
        if self.application_image:
            lines.extend([f"应用镜像 `{self.application_image}`。", ""])
        for case in self.cases:
            lines.append(f"- `{case.id}` · {case.status} · {case.phase} · {case.duration_seconds:.2f}s · {case.success}")
            if case.error_type:
                location = f" · `{case.error_location}`" if case.error_location else ""
                lines.append(f"  - 故障 `{case.error_type}`{location}")
            if case.target:
                workspaces = ", ".join(case.target.workspace_ids)
                lines.append(f"  - 目标 `{case.target.lane}` · `{case.target.database_id}` · {workspaces}")
            for action in case.cleanup:
                lines.append(f"  - 恢复 {action['resource']} · `{action['status']}`")
            if case.segment:
                lines.append(f"  - [用例报告和产物]({case.segment})")
            if case.temporary_cleanup:
                for workspace in case.temporary_cleanup["workspaces"]:
                    removed = ", ".join(workspace["collections_removed"])
                    lines.append(f"  - Workspace `{workspace['workspaceId']}` · 清理集合 {removed} · 已停用 · 物理清除待核验")
                for workspace in case.temporary_cleanup.get("verified_absent_workspaces", ()):
                    lines.append(f"  - Workspace `{workspace}` · 未完成启动，已核验不存在")
            if case.status != "passed":
                roles = "".join(f" --role {role}" for role in case.roles)
                lines.append(f"  - 重跑 `./ontology-tests run --mode {self.mode} --case {case.id}{roles}`")
        (directory / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _resolve_entry(entry):
    module, name = entry.split(":", 1)
    return getattr(import_module(module), name)


def _restore(ctx, result):
    def restore(label, callback, status):
        try:
            ctx._runtime.verify(ctx.target)
            callback()
        except Exception as exc:
            result.cleanup.append({"resource": label, "status": "blocked", "error_type": type(exc).__name__})
            result.recovery_required = True
            return False
        else:
            result.cleanup.append({"resource": label, "status": status})
            return True

    for label, callback in ctx._wait:
        if not restore(label, callback, "terminal"):
            return
    for label, callback in reversed(ctx._cleanup):
        restore(label, callback, "restored")


def _execute(item, result, mode, runtime, run_id, directory, resolve_entry):
    from httpx import RequestError

    started = monotonic()
    target = None
    try:
        if item.case.mode != mode or runtime is None:
            raise EnvironmentBlocked("execution runtime unavailable")
        if item.case.scope == "empty":
            if runtime.provision is None:
                raise EnvironmentBlocked("empty target allocation unavailable")
            result.recovery_required = True
            target = runtime.provision(run_id)
            target.validate("empty")
            result.allocated = True
            result.recovery_required = False
        else:
            target = runtime.fixed
            if target is None:
                raise EnvironmentBlocked("fixed target unavailable")
            target.validate("fixed")
        result.phase = "verify"
        runtime.verify(target)
        result.target = target
        result.phase = "execute"
        entry = resolve_entry(item.case.entry)
        for index, role in enumerate(item.roles or (None,)):
            if index:
                result.phase = "verify"
                runtime.verify(target)
                result.phase = "execute"
            with runtime.client(target) as client, ExitStack() as clients:
                ctx = CaseContext(run_id, item.case.id, mode, role, target, client, directory,
                                  runtime, item.case.supporting_roles, clients)
                try:
                    entry(ctx)
                finally:
                    _restore(ctx, result)
            if result.recovery_required:
                break
        result.status = "passed"
    except Exception as exc:
        if result.phase == "execute" and not isinstance(exc, (EnvironmentBlocked, RequestError)):
            result.status = "failed"
        result.error_type = type(exc).__name__
        for frame, line in walk_tb(exc.__traceback__):
            source = Path(frame.f_code.co_filename)
            if source.parent == CATALOG.parent:
                result.error_location = f"{source.name}:{line}"
    finally:
        if result.allocated and not result.recovery_required and runtime.release is not None:
            try:
                runtime.release(target)
            except Exception as exc:
                result.cleanup.append({"resource": "empty allocation", "status": "blocked",
                                       "error_type": type(exc).__name__})
                result.recovery_required = True
            else:
                result.cleanup.append({"resource": "empty allocation", "status": "released"})
        if result.recovery_required:
            result.phase = "restore"
            if result.status != "failed":
                result.status = "blocked"
        elif result.status == "passed":
            result.phase = "finished"
        result.duration_seconds = round(monotonic() - started, 3)


def run_cases(selected, mode, *, runtime=None, reports_dir=Path("reports/ontology"),
              recovery_file=Path(".ontology-test-state/blocked.json"), run_id=None,
              resolve_entry: Callable = _resolve_entry, completed=()) -> RunReport:
    run_id = run_id or uuid4().hex
    if not ID.fullmatch(run_id):
        raise ValueError("invalid run ID")
    directory = Path(reports_dir) / run_id
    directory.mkdir(parents=True)
    recovery_file = Path(recovery_file)
    completed = set(completed)
    results = {}
    for item in selected:
        case = item.case
        result = CaseResult(case.id, item.roles, case.supporting_roles, case.scope, case.success, case.requires)
        results[case.id] = result
        if recovery_file.exists():
            result.error_type = "RecoveryRequired"
        elif any(dependency not in completed for dependency in case.requires):
            result.error_type = "DependencyUnmet"
        else:
            recovery_file.parent.mkdir(parents=True, exist_ok=True)
            with recovery_file.open("x", encoding="utf-8") as file:
                json.dump({"run_id": run_id, "case_id": case.id}, file)
            _execute(item, result, mode, runtime, run_id, directory, resolve_entry)
            if not result.recovery_required:
                recovery_file.unlink()
            if result.status == "passed":
                completed.add(case.id)
    report = RunReport(run_id, mode, list(results.values()))
    report.write(directory)
    return report


def _read_json(path, *, private=False):
    with path.open("r", encoding="utf-8") as file:
        if private and os.name == "posix":
            mode = os.fstat(file.fileno()).st_mode
            if not stat.S_ISREG(mode) or stat.S_IMODE(mode) not in {0o400, 0o600}:
                raise ValueError("invalid private test credential file")
        return json.load(file)


def _local_runtime(args):
    expected = _read_json(args.target_file)
    if expected.get("mode", "fixed") != args.mode:
        raise EnvironmentBlocked("model mode does not match the prepared test lane")
    targets = {lane: Target(lane, value["database_id"], tuple(value["workspace_ids"]))
               for lane, value in expected.items() if lane in {"auto", "empty"}}
    credentials = {}
    if args.credentials_file:
        credentials = {
            lane: {role: {alias: Credential(**data) for alias, data in identities.items()}
                   for role, identities in roles.items()}
            for lane, roles in _read_json(args.credentials_file, private=True).items()
            if lane in targets
        }
    maintenance = _read_json(args.maintenance_file, private=True) if args.maintenance_file else {}
    return TargetRuntime(fixed=targets.get("auto"), credentials=credentials, ca_file=args.ca_file,
                         maintenance=maintenance,
                         provision=(lambda _: targets["empty"]) if "empty" in targets else None)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="ontology-tests")
    parser.add_argument("command", choices=("list", "plan", "run", "verify"))
    parser.add_argument("--mode", choices=sorted(MODES), default="fixed")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--tag", action="append", default=[])
    parser.add_argument("--role", choices=sorted(ROLES), action="append", default=[])
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--reports", type=Path, default=Path("reports/ontology"))
    parser.add_argument("--target-file", type=Path)
    parser.add_argument("--credentials-file", type=Path)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--recovery-file", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--segment", help=argparse.SUPPRESS)
    parser.add_argument("--completed-case", action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--maintenance-file", type=Path, help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def select_from_args(cases, args):
    if args.all and (args.case or args.tag or args.role):
        raise ValueError("--all cannot be combined with case, tag, or role filters")
    return select_cases(cases, ids=args.case, tags=args.tag, roles=args.role, mode=args.mode)


def main(argv=None):
    args = parse_args(argv)
    if args.command == "verify":
        try:
            runtime = _local_runtime(args)
            runtime.fixed.validate("fixed")
            runtime.verify(runtime.fixed)
        except TargetUnavailable:
            return 3  # Internal distinction for starting stopped containers after a transport failure.
        except (EnvironmentBlocked, OSError, ValueError, TypeError, KeyError, AttributeError):
            return 2
        return 0
    try:
        cases = load_cases()
        if args.command == "list":
            if args.all or args.case or args.tag or args.role:
                cases = [item.case for item in select_from_args(cases, args)]
            print(json.dumps({"cases": [asdict(case) for case in cases]}, ensure_ascii=False, indent=2))
            return 0
        selected = select_from_args(cases, args)
        if args.command == "plan":
            plan = [{**asdict(item.case), "roles": item.roles} for item in selected]
            print(json.dumps({"mode": args.mode, "cases": plan}, ensure_ascii=False, indent=2))
            return 0
        if args.recovery_file is None:
            raise ValueError("--recovery-file is required for run")
        if args.segment:
            selected = [item for item in selected if item.case.id == args.segment]
            if not selected or set(args.completed_case) != set(selected[0].case.requires):
                raise ValueError("invalid case segment or completed dependencies")
    except (ValueError, TypeError, OSError, KeyError) as exc:
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(message, file=sys.stderr)
        return 2
    runtime = None
    if args.target_file:
        try:
            runtime = _local_runtime(args)
        except (ValueError, TypeError, OSError, KeyError, AttributeError, EnvironmentBlocked):
            pass
    try:
        report = run_cases(selected, args.mode, runtime=runtime, reports_dir=args.reports,
                           recovery_file=args.recovery_file, run_id=args.run_id, completed=args.completed_case)
    except (ValueError, OSError) as exc:
        print(f"cannot write ontology test state or report ({type(exc).__name__})", file=sys.stderr)
        return 2
    print(args.reports / report.run_id / "result.json")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
