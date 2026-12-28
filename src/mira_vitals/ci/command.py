"""``mira-vitals ci start | mark <name> | report``.

Exit status is always 0. Problems are printed as ``::warning::`` lines,
which GitHub and Forgejo both render as annotations, and recorded in the
document's ``warnings``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import sys
import time
from typing import Any

from .. import collector_identity
from . import cgroup, export, junit, marks, optimizations, platforms, probe, record
from .http import Deadline

DEFAULT_BUDGET_SECONDS = 60.0
DEFAULT_MAX_TESTS = 20000
DEFAULT_SELECT_BUDGET_SECONDS = 600.0


_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029\u0085]")


def _line(text: Any) -> str:
    """Untrusted text (test, step and job names, warnings) made safe to print.

    The runner reads `::command::` workflow commands from the start of any
    stdout line, and a test name can carry a newline (`&#10;` in JUnit XML).
    So every control character, line and paragraph separators included,
    becomes a space: nothing printed can start a new line.
    """
    return _CONTROL.sub(" ", str(text))


def _cell(text: Any, limit: int = 160) -> str:
    """:func:`_line`, then made safe inside a markdown table cell and code
    span: no pipe ends the cell, no backtick ends the span."""
    return _line(text)[:limit].replace("|", "\\|").replace("`", "'")


def _warn(message: str) -> None:
    # One line: a newline in a warning would let its text start a command.
    print(f"::warning title=mira-vitals ci::{_line(message)[:900]}", flush=True)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mira-vitals ci", description="CI-health telemetry. Never fails the build.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("start", help="Open the job's clock and take a resource baseline (first step).")
    # Internal: the detached CPU sampler `start` launches.
    sub.add_parser("sample", help=argparse.SUPPRESS)
    mark = sub.add_parser("mark", help="Close a phase named after this mark.")
    mark.add_argument("name")
    report = sub.add_parser("report", help="Measure, write ci-health.json, export (last step, if: always()).")
    report.add_argument("--junit", action="append", default=[], help="JUnit XML file or glob; repeatable.")
    report.add_argument(
        "--cache",
        action="append",
        default=[],
        help="name=hit outcome of a cache restore, e.g. uv=true; repeatable. Empty values are ignored.",
    )
    report.add_argument("--outcome", help="The job's status so far (success/failure/cancelled).")
    report.add_argument("--selection", help="Test-selection record (default: selection.json in the state dir).")
    report.add_argument("--workers-file", help="Per-worker record (default: workers.json in the state dir).")
    report.add_argument("--workers", type=int, help="xdist worker count, when no workers file says it.")
    report.add_argument("--quarantine", help="Quarantined test ids (default: quarantine.json in the state dir).")
    report.add_argument("--output", default="ci-health.json")
    report.add_argument("--no-export", action="store_true", help="Write the document only.")
    report.add_argument("--no-platform", action="store_true", help="Skip the platform adapter.")
    report.add_argument("--max-tests", type=int, default=DEFAULT_MAX_TESTS, help="Cap on exported ci.test records.")
    report.add_argument("--budget", type=float, default=DEFAULT_BUDGET_SECONDS, help="Seconds for the whole report.")
    report.add_argument("--quiet", action="store_true")
    sel = sub.add_parser("select", help="Which test files this change needs (writes selection.json).")
    sel.add_argument("--base", required=True, help="Base revision (the PR's base SHA).")
    sel.add_argument("--head", required=True, help="Head revision (the checked-out SHA).")
    sel.add_argument("--repo", default=".", help="Project root inside the checkout.")
    sel.add_argument("--mode", choices=["advisory", "enforce"], help="Overrides select.policy.")
    sel.add_argument("--event", help="The triggering event (default: GITHUB_EVENT_NAME).")
    sel.add_argument("--output", help="selection.json path (default: the state dir).")
    sel.add_argument("--args-out", help="Test files to run, one per line; empty means the whole suite.")
    sel.add_argument("--budget", type=float, default=DEFAULT_SELECT_BUDGET_SECONDS)
    inp = sub.add_parser(
        "inputs", help="Record which data files each test file reads (writes the data map select.data_map names)."
    )
    inp.add_argument("--repo", default=".", help="Project root inside the checkout.")
    inp.add_argument("--output", help="Map path (default: select.data_map, else mira-vitals-inputs.json).")
    inp.add_argument("--python", help="The project's Python, whose pytest runs the tests (default: this one).")
    inp.add_argument("--jobs", type=int, default=2, help="Test files recorded at once.")
    inp.add_argument("--timeout", type=float, default=900.0, help="Seconds per test file.")
    inp.add_argument("--only", action="append", default=[], help="Record just these test files (repeatable).")
    inp.add_argument("--budget", type=float, default=4 * 3600.0)
    inp.add_argument("pytest_args", nargs="*", help="Extra pytest arguments, after --.")
    return parser


def _select_table(repo: str) -> dict[str, Any] | None:
    """The `[select]` table from the repository's mira-vitals configuration."""
    from .. import config as cfg

    for filename, keys in cfg.CONFIG_SOURCES:
        table = cfg._read_table(os.path.join(repo, filename), keys)
        if table is not None:
            section = table.get("select")
            return section if isinstance(section, dict) else None
    return None


def _select(args: argparse.Namespace, env: dict[str, str]) -> None:
    from . import select as selector

    if not args.event:
        args.event = env.get("GITHUB_EVENT_NAME") or env.get("GITEA_EVENT_NAME")
    output = args.output or optimizations.default_path(env, "selection.json")
    try:
        table = _select_table(args.repo)
    except Exception as exc:  # noqa: BLE001 - a bad config is a full run
        table = {"policy": f"invalid config: {exc}"[:200]}
    doc = selector.main_select(args, env, table)
    try:
        selector.write_outputs(doc, output, args.args_out)
    except OSError as exc:
        # No args file means the caller runs the whole suite: still safe.
        _warn(f"could not write the selection: {exc}")
    verdict = (
        f"{doc['decision']} ({', '.join(doc['triggers'])})"
        if doc["triggers"]
        else f"{doc['decision']}: {doc.get('selected')} of {doc.get('total')} test files"
    )
    print(f"mira-vitals ci select: policy {doc['policy']}, decision {verdict}, ran {doc['mode']}")
    for gate in doc.get("gates") or []:
        state = "open (" + ", ".join(gate["reasons"][:3]) + ")" if gate["open"] else "closed"
        skipping = " -> deselected" if gate["keyword"] in (doc.get("deselected_keywords") or []) else ""
        print(f"  gate {gate['name']} [{gate['keyword']}, {gate['policy']}]: {state}{skipping}")
    for err in doc.get("errors") or []:
        _warn(f"select: {err}")


def _inputs(args: argparse.Namespace) -> None:
    """Record the data map. A test file whose recording cannot be trusted maps
    to everything, so a partial failure only costs selection, never safety."""
    import subprocess

    from . import inputs
    from . import select as selector

    settings = selector.Settings.from_table(_select_table(args.repo))
    repo = args.repo
    test_files = [f for f in selector.tracked_files(repo) if f.endswith(".py") and selector.matches(f, settings.test_globs)]
    if args.only:
        test_files = [f for f in test_files if f in set(args.only)]
    graph = selector.ruff_graph(repo, settings.ruff_paths)
    head = (
        subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=False).stdout.strip()
        or None
    )
    doc = inputs.record(
        repo, test_files, graph, python=args.python, extra_args=args.pytest_args, jobs=args.jobs,
        timeout=args.timeout, commit=head,
    )
    output = args.output or os.path.join(repo, settings.data_map or "mira-vitals-inputs.json")
    inputs.write_map(doc, output)
    universal = sum(1 for e in doc["tests"].values() if inputs.UNIVERSAL in e["inputs"])
    print(f"mira-vitals ci inputs: {len(doc['tests'])} test files recorded, {universal} read everything -> {output}")
    for rel, entry in doc["tests"].items():
        if entry.get("universal_because"):
            print(f"  {rel}: {entry['universal_because']}")


def _baseline_path(env: dict[str, str]) -> str:
    return os.path.join(marks.state_dir(env), "cgroup-start.json")


def _samples_path(env: dict[str, str]) -> str:
    return os.path.join(marks.state_dir(env), "cpu-samples.jsonl")


def _stop_path(env: dict[str, str]) -> str:
    return os.path.join(marks.state_dir(env), "cpu-samples.stop")


def _probe_path(env: dict[str, str]) -> str:
    return os.path.join(marks.state_dir(env), "speed-probe.json")


def _node_name(env: dict[str, str]) -> str | None:
    # The node the runner pod ran on, for co-tenancy. ARC does not set it
    # by default: the runner template exposes it through the downward API
    # (env NODE_NAME from spec.nodeName). Without it the store maps the
    # pod (runner_name) to its node from cluster metrics.
    names = ("MIRA_VITALS_NODE_NAME", "NODE_NAME", "K8S_NODE_NAME", "KUBERNETES_NODE_NAME")
    return next((env[k] for k in names if env.get(k)), None)


def _repository_is_private(env: dict[str, str]) -> bool:
    """Only what the platform's own event says about this very repository
    counts. Anything missing, unreadable or odd reads as public."""
    try:
        path = env.get("GITHUB_EVENT_PATH") or ""
        if os.path.getsize(path) > optimizations.MAX_FILE_BYTES:
            return False
        with open(path, encoding="utf-8") as handle:
            repo = json.load(handle)["repository"]
        return (
            repo["private"] is True
            and repo.get("visibility", "private") == "private"
            and repo["full_name"] == env.get("GITHUB_REPOSITORY")
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False


def _probe(env: dict[str, str]) -> None:
    """The speed probe. Its line in the job's log is there also when the job is
    killed before its report. It names the runner, as the platform's own log
    does, but not the node: a public repository's logs are public."""
    speed = "not probed"
    try:
        budget = probe.seconds(env)
        if budget > 0:
            result = probe.run(budget)
            speed = probe.describe(result)
            with open(_probe_path(env), "w", encoding="utf-8") as handle:
                json.dump(result, handle)
    except (OSError, ValueError, ArithmeticError) as exc:
        _warn(f"speed probe: {exc}")
    print(_line(f"mira-vitals ci: runner {env.get('RUNNER_NAME') or 'unknown'}, speed {speed}"), flush=True)


def _read_probe(env: dict[str, str]) -> dict[str, Any] | None:
    try:
        with open(_probe_path(env), encoding="utf-8") as handle:
            return probe.clean(json.loads(handle.read(4096)))
    except (OSError, ValueError, RecursionError):  # the last: nested brackets, before Python 3.12
        return None


def _start(env: dict[str, str]) -> None:
    marks.record(marks.START, env=env)
    # Before the baseline: the probe's CPU is not the job's.
    _probe(env)
    root = env.get("MIRA_VITALS_CGROUP_ROOT") or cgroup.ROOT
    baseline = cgroup.read(root)
    try:
        with open(_baseline_path(env), "w", encoding="utf-8") as handle:
            json.dump(baseline, handle)
    except OSError as exc:
        _warn(f"could not save the resource baseline: {exc}")
    # A detached sampler for peak CPU (the average alone hides contention).
    # Only where the cgroup is readable; it stops itself (see sample_loop).
    if baseline.get("cpu_usage_usec") is not None and env.get("MIRA_VITALS_CI_NO_SAMPLER") != "1":
        import subprocess

        try:
            subprocess.Popen(  # noqa: S603 - our own interpreter and module, fixed argv
                [sys.executable, "-P", "-m", "mira_vitals", "ci", "sample"],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                start_new_session=True, close_fds=True,
            )
        except OSError as exc:
            _warn(f"could not start the CPU sampler: {exc}")


def _sample(env: dict[str, str]) -> None:
    cgroup.sample_loop(env.get("MIRA_VITALS_CGROUP_ROOT") or cgroup.ROOT, _samples_path(env), _stop_path(env))


def _read_samples(env: dict[str, str]) -> list[dict[str, Any]]:
    try:
        with open(_stop_path(env), "w", encoding="utf-8"):
            pass
    except OSError:
        pass
    out: list[dict[str, Any]] = []
    try:
        with open(_samples_path(env), encoding="utf-8") as handle:
            for line in handle:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and all(isinstance(item.get(k), (int, float)) for k in ("t", "u")):
                    out.append(item)
    except OSError:
        return []
    return out[: cgroup.MAX_SAMPLES]


def _caches(pairs: list[str], env: dict[str, str], warnings: list[str]) -> dict[str, bool]:
    out: dict[str, bool] = {}
    items = list(pairs)
    for key, value in env.items():
        if key.startswith("MIRA_VITALS_CACHE_"):
            items.append(f"{key[len('MIRA_VITALS_CACHE_'):].lower()}={value}")
    for item in items:
        for piece in item.split(","):
            if "=" not in piece:
                continue
            name, value = (s.strip() for s in piece.split("=", 1))
            if not value:
                continue  # an action that never ran leaves its output empty
            if not marks.valid_name(name.lower()):
                warnings.append(f"cache name {name!r} ignored (lowercase identifier, max 48)")
                continue
            out[name.lower()] = value.lower() in ("true", "1", "yes", "hit")
    return out


def _identity(env: dict[str, str], platform: str | None) -> dict[str, Any]:
    server = (env.get("GITHUB_SERVER_URL") or "").rstrip("/")
    repo = env.get("GITHUB_REPOSITORY")
    run_id = env.get("GITHUB_RUN_ID")
    url = f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else None

    def as_int(key: str) -> int | None:
        value = env.get(key) or ""
        return int(value) if value.isdigit() else None

    return {
        "repository": repo,
        "platform": platform,
        "workflow": env.get("GITHUB_WORKFLOW"),
        "job": env.get("GITHUB_JOB"),
        "run_id": as_int("GITHUB_RUN_ID"),
        "run_attempt": as_int("GITHUB_RUN_ATTEMPT"),
        "run_number": as_int("GITHUB_RUN_NUMBER"),
        "sha": env.get("GITHUB_SHA"),
        "ref": env.get("GITHUB_REF_NAME"),
        "event": env.get("GITHUB_EVENT_NAME"),
        "runner_name": env.get("RUNNER_NAME"),
        "node_name": _node_name(env),
        "runner_os": env.get("RUNNER_OS"),
        "runner_arch": env.get("RUNNER_ARCH"),
        "url": url,
        **optimizations.pr_linkage(env),
        "merged_pr_number": None,
    }


def _summary_markdown(doc: dict[str, Any], export_status: dict[str, Any]) -> str:
    job = doc["job"]

    def s(value: Any) -> str:
        if value is None:
            return "n/a"
        minutes, seconds = divmod(float(value), 60)
        return f"{int(minutes)}m {seconds:04.1f}s" if minutes else f"{seconds:.1f}s"

    lines = [f"### CI health: {_cell(job.get('name'))}", ""]
    lines.append(f"- Queue wait: **{s(job.get('queue_wait_seconds'))}** ({job.get('queue_basis') or 'no platform data'})")
    lines.append(f"- Job so far: **{s(job.get('wall_seconds'))}** ({job.get('wall_basis') or 'no clock'})")
    runner = doc["runner"] or {}
    if runner.get("cpu_usage_usec") is not None:
        throttled = runner.get("cpu_throttled_usec")
        peak = runner.get("memory_peak_bytes")
        lines.append(
            f"- Runner CPU: {s(runner['cpu_usage_usec'] / 1e6)} used, "
            f"{s(throttled / 1e6) if throttled is not None else 'n/a'} throttled, "
            f"limit {runner.get('cpu_limit_cores') or 'none'} cores; "
            f"memory peak {f'{round(peak / 2**20)} MiB' if peak is not None else 'n/a'}"
            + ("" if runner.get("baseline") else " (no start baseline: counters may span earlier work)")
        )
    if runner.get("cpu_peak_cores") is not None:
        lines.append(
            f"- Runner CPU peak {runner['cpu_peak_cores']} cores, p95 {runner.get('cpu_p95_cores')}, "
            f"average {runner.get('cpu_avg_cores')} ({runner.get('cpu_samples')} samples)"
        )
    if runner.get("probe"):
        lines.append(f"- Runner speed at the start: {_cell(probe.describe(runner['probe']), 240)}")
    node = doc["identity"].get("node_name")
    if node:
        lines.append(f"- Node: {_cell(node, 80)}")
    if doc["caches"]:
        lines.append("- Caches: " + ", ".join(f"{k} {'hit' if v else 'miss'}" for k, v in sorted(doc["caches"].items())))
    opts = doc.get("optimizations") or {}
    par = opts.get("parallelism")
    if par:
        lines.append(
            f"- Parallelism: {par.get('count')} xdist workers, database per worker: "
            f"{_cell(par.get('db_isolated') or 'unknown', 10)}"
            + (f", imbalance {par['imbalance']}" if par.get("imbalance") is not None else "")
        )
    sel = opts.get("selection")
    if sel:
        lines.append(
            f"- Test selection ({_cell(sel.get('policy') or 'n/a', 12)}): ran {sel['mode']}, "
            f"selector chose {_cell(sel.get('decision') or sel['mode'], 12)}, {sel.get('selected')} of "
            f"{sel.get('total')} {_cell(sel.get('count_unit') or 'tests', 8)}"
            + (f"; full because {_cell(', '.join(sel['triggers']), 120)}" if sel.get("triggers") else "")
            + (f"; **{sel['escapes']} escape(s)**" if sel.get("escapes") else "")
        )
    steps = sorted(
        (st for st in job.get("steps") or [] if st.get("duration_seconds") is not None),
        key=lambda st: st["duration_seconds"],
        reverse=True,
    )[:8]
    if steps:
        lines += ["", "| Slowest steps | Time |", "|---|---|"]
        lines += [f"| {_cell(st['name'])} | {s(st['duration_seconds'])} |" for st in steps]
    if doc["phases"]:
        lines += ["", "| Phase | Time |", "|---|---|"]
        lines += [f"| {_cell(p['name'])} | {s(p['duration_seconds'])} |" for p in doc["phases"]]
    summary = (doc["tests"] or {}).get("summary")
    if summary:
        lines += [
            "",
            f"**Tests:** {summary['count']} in {s(summary['total_seconds'])} (sum of test times); "
            f"p50 {s(summary['p50_seconds'])}, p90 {s(summary['p90_seconds'])}, p99 {s(summary['p99_seconds'])}; "
            f"{summary['tests_for_80pct_time']} tests take 80% of the time; "
            f"slowest 10% take {round((summary['slowest_10pct_share'] or 0) * 100)}%.",
            "",
            "| Slowest tests | Time |",
            "|---|---|",
        ]
        lines += [f"| `{_cell(junit.test_id(c), 120)}` | {s(c['duration_seconds'])} |" for c in summary["slowest"][:10]]
    other = [
        j
        for j in (doc.get("platform") or {}).get("jobs") or []
        if not j.get("self") and j.get("queue_wait_seconds") is not None
    ]
    if other:
        lines += ["", "| Other jobs in this run | Queue wait | Duration |", "|---|---|---|"]
        lines += [f"| {_cell(j['name'])} | {s(j['queue_wait_seconds'])} | {s(j['duration_seconds'])} |" for j in other]
    lines += ["", f"_Export: metrics {export_status.get('metrics')}, logs {export_status.get('logs')}._"]
    return "\n".join(lines) + "\n"


def _report(args: argparse.Namespace, env: dict[str, str]) -> None:
    deadline = Deadline(max(5.0, args.budget))
    warnings: list[str] = []
    platform_name = None if args.no_platform else platforms.detect(env)

    platform, note = (None, "platform adapter disabled")
    if not args.no_platform:
        platform, note = platforms.fetch(env, deadline)
        if platform is None and platform_name is not None:
            warnings.append(note)
        if platform is not None:
            warnings.extend(platform.pop("warnings", None) or [])

    all_marks = marks.load(env)
    cases, files, problems = junit.collect(args.junit) if args.junit else ([], [], [])
    warnings.extend(problems)

    baseline = None
    try:
        with open(_baseline_path(env), encoding="utf-8") as handle:
            baseline = json.load(handle)
    except (OSError, json.JSONDecodeError):
        baseline = None
    runner = cgroup.delta(cgroup.read(env.get("MIRA_VITALS_CGROUP_ROOT") or cgroup.ROOT), baseline)
    runner.update(cgroup.summarize_samples(_read_samples(env)))
    runner["probe"] = _read_probe(env)

    identity = collector_identity()
    # The action runs the code from its own checkout, so the ref it was
    # pinned to is the truth -- not whatever mira-vitals distribution happens
    # to be installed on the runner, whose metadata collector_identity reads.
    if env.get("MIRA_VITALS_CI_REVISION"):
        identity["revision"] = env["MIRA_VITALS_CI_REVISION"]
        identity["source"] = "action-checkout"

    ident = _identity(env, (platform or {}).get("platform") or platform_name)
    ident["merged_pr_number"] = ((platform or {}).get("run") or {}).get("merged_pr_number")
    opts = {
        "selection": optimizations.selection(
            args.selection or optimizations.default_path(env, "selection.json"), warnings
        ),
        "parallelism": optimizations.workers(
            args.workers_file or optimizations.default_path(env, "workers.json"), args.workers, warnings
        ),
    }
    quarantined = optimizations.quarantine(
        args.quarantine or optimizations.default_path(env, "quarantine.json"), warnings
    )
    for case in cases:
        case["quarantined"] = junit.test_id(case) in quarantined
    sel_opts = opts.get("selection")
    if sel_opts is not None and (
        sel_opts.get("skipped_files") is not None or sel_opts.get("skipped_keywords") is not None
    ):
        # An escape: a test the selector would have skipped (advisory) or did
        # skip, that failed. In advisory mode every test ran, so this is the
        # direct proof a selection would have been unsafe. A closed gate's
        # tests are the ones pytest's case-insensitive `-k` would match.
        skipped = set(sel_opts.get("skipped_files") or [])
        keywords = [k.lower() for k in sel_opts.get("skipped_keywords") or []]

        def would_skip(test_id: str) -> bool:
            return test_id.split("::", 1)[0] in skipped or any(k in test_id.lower() for k in keywords)

        escaped = sorted(
            {
                junit.test_id(c)
                for c in cases
                if c.get("outcome") in ("failed", "error") and would_skip(junit.test_id(c))
            }
        )
        sel_opts["escapes"] = len(escaped)
        sel_opts["escape_ids"] = escaped[:50]
        sel_opts["skipped"] = len(skipped)
    if sel_opts is not None:
        # The file and keyword lists served the escape check; the exported
        # record keeps the counts and the closed gates' names.
        sel_opts.pop("skipped_files", None)
        sel_opts.pop("skipped_keywords", None)

    doc = record.build(
        identity=ident,
        platform=platform,
        platform_note=note,
        marks=all_marks,
        phases=marks.phases(all_marks),
        tests=cases,
        test_files=files,
        caches=_caches(args.cache, env, warnings),
        runner=runner,
        outcome=args.outcome,
        warnings=warnings,
        generated_by=identity,
        optimizations=opts,
        max_cases=max(0, args.max_tests),
    )

    export_status: dict[str, Any] = {"metrics": "skipped", "logs": "skipped", "notes": ["--no-export"]}
    if not args.no_export:
        now_ns = int(time.time() * 1e9)
        export_status = export.send(
            env,
            metrics_body=record.otlp_metrics_body(doc, now_ns),
            logs_bodies=record.otlp_logs_bodies(doc, now_ns, max_tests=max(0, args.max_tests)),
            deadline=deadline,
        )
    doc["export"] = export_status
    # The store has the node now. A public repository's log and summary are
    # public, and so is the document once a workflow uploads it.
    if not _repository_is_private(env):
        doc["identity"]["node_name"] = None
    for item in export_status.get("notes") or []:
        if item not in ("--no-export",) and "no OTLP endpoint" not in item:
            warnings.append(item)

    try:
        with open(args.output, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, sort_keys=True)
            handle.write("\n")
    except OSError as exc:
        warnings.append(f"could not write {args.output}: {exc}")

    markdown = _summary_markdown(doc, export_status)
    summary_path = env.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as handle:
                handle.write(markdown)
        except OSError:
            pass
    if not args.quiet:
        print(markdown)
    for message in warnings:
        _warn(message)


def _deadline_seconds(budget: float) -> float:
    """The whole command's wall-clock limit: the request budget plus room
    for parsing and writing."""
    return max(5.0, budget) + 15.0


class _OutOfTime(Exception):
    pass


def _on_alarm(signum: int, frame: Any) -> None:
    raise _OutOfTime()


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    """Always returns 0. See the module docstring."""
    env = dict(os.environ if env is None else env)
    try:
        args = _parser().parse_args(argv)
    except SystemExit:
        _warn("bad arguments; nothing measured")
        return 0
    # A wall-clock deadline for the whole command, on top of the per-request
    # timeouts: parsing a huge report or a slow disk must not hold a job up
    # either. POSIX main thread only; elsewhere the request budget still holds.
    budget = getattr(args, "budget", DEFAULT_BUDGET_SECONDS)
    deadline_set = False
    previous: Any = None
    if hasattr(signal, "SIGALRM"):
        try:
            previous = signal.signal(signal.SIGALRM, _on_alarm)
            signal.setitimer(signal.ITIMER_REAL, _deadline_seconds(budget))
            deadline_set = True
        except ValueError:  # not the main thread
            pass
    try:
        if args.command == "start":
            _start(env)
        elif args.command == "sample":
            _sample(env)
        elif args.command == "mark":
            marks.record(args.name, env=env)
        elif args.command == "report":
            _report(args, env)
        elif args.command == "select":
            _select(args, env)
        elif args.command == "inputs":
            _inputs(args)
        else:
            _warn("usage: mira-vitals ci start | mark <name> | report | select")
    except _OutOfTime:
        _warn(f"{args.command} ran out of its {budget:.0f} s budget; stopped, nothing more measured")
    except Exception as exc:  # noqa: BLE001 - the contract: never fail the build
        _warn(f"{args.command or 'ci'} failed: {type(exc).__name__}: {str(exc)[:300]}")
    finally:
        if deadline_set:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
