"""pytest plugin: track class attribute reads across the test suite.

    pytest --unused-attrs [--unused-attrs-root DIR] [--unused-attrs-fail]

Findings are coverage-bound: attributes are only verified on the classes
your tests actually exercise.
"""
from __future__ import annotations

import json
import os
import re
from typing import TYPE_CHECKING, Any, TypedDict

if TYPE_CHECKING:
    from _pytest.terminal import TerminalReporter
    from xdist.workermanage import WorkerController

import pytest

from ._runtime import Report, Tracker
from ._static import analyze, prepare_cache


class WorkerReport(TypedDict):
    """Define the worker evidence consumed by the controller."""
    exercised: list[str]
    unexercised: list[str]
    uninstantiated: list[str]
    evidence: list[list[Any]]


_TRACKER = pytest.StashKey[Tracker]()
_WORKERS = pytest.StashKey[list[WorkerReport | None]]()
_ROOT = pytest.StashKey[str]()


def pytest_addoption(parser: pytest.Parser, pluginmanager: pytest.PytestPluginManager) -> None:
    # Explicit -p imports the module before pytest scans installed entry points.
    # Keep the historical entry point (including -p no:unused_attributes).
    """Register the plugin's command-line options with pytest."""
    if pluginmanager.hasplugin(__name__):
        pluginmanager.set_blocked("unused_attributes")
    group = parser.getgroup("unused_attributes")
    group.addoption("--unused-attrs", action="store_true",
                    help="report class attributes that are written but never "
                         "read during the test run")
    group.addoption("--unused-attrs-root", metavar="DIR", default=None,
                    help="source tree to analyze (default: pytest rootdir)")
    group.addoption("--unused-attrs-exclude-module", action="append", default=[],
                    metavar="REGEX", help="exclude matching root-relative module names (repeatable)")
    group.addoption("--unused-attrs-fail", action="store_true",
                    help="fail the test session if never-read attributes "
                         "are found")
    group.addoption("--unused-attrs-report-dir", metavar="DIR", default=None,
                    help="write per-process JSON findings to DIR/<worker>.json "
                         "(use with pytest-xdist: workers never reach the "
                         "controller's terminal summary)")


def pytest_configure(config: pytest.Config) -> None:
    """Create and start the tracker when unused-attribute checks are enabled."""
    if not config.getoption("--unused-attrs"):
        return
    root = config.getoption("--unused-attrs-root") or str(config.rootpath)
    verbose = config.getoption("verbose", 0) > 0
    excluded = tuple(config.getoption("--unused-attrs-exclude-module"))
    cache_dir = None
    if getattr(config, "cache", None) is not None:
        try:
            cache_dir = prepare_cache(config.cache.mkdir("unused_attributes"))
        except OSError:
            pass  # Continue with an uncached scan.
    try:
        analysis = analyze(root, exclude_modules=excluded, cache_dir=cache_dir)
    except re.error as exc:
        raise pytest.UsageError(f"invalid module exclusion regex: {exc}") from exc
    tracker = Tracker(analysis, verbose=verbose)
    tracker.start(register_exit=False)
    config.stash[_TRACKER] = tracker
    config.stash[_WORKERS] = []
    config.stash[_ROOT] = os.path.abspath(root)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: WorkerController, error: object) -> None:
    """Collect a finished worker's evidence or record that it is missing."""
    config = node.config
    if _WORKERS in config.stash:
        config.stash[_WORKERS].append(
            None if error else (getattr(node, "workeroutput", None) or {}).get("unused_attrs"))


def _merge_workers(result: Report, workers: list[WorkerReport | None], root: str) -> None:
    """Combine worker evidence and rerender the controller's report."""
    exercised = set(result.exercised)
    unexercised = set(result.unexercised)
    skipped = set(result.uninstantiated)
    for worker in workers:
        if worker is None:
            continue
        exercised.update(worker["exercised"])
        unexercised.update(worker["unexercised"])
        skipped.update(worker["uninstantiated"])
        for path, line, name, owner, flags, *target in worker["evidence"]:
            result.observe((os.path.join(root, path), line, name, owner), flags, *target)
    result.exercised = sorted(exercised)
    result.unexercised = sorted(unexercised - exercised - skipped)
    result.uninstantiated = sorted(skipped - exercised)
    result.render()


def _publish_report(config: pytest.Config, result: Report, root: str,
                    output_directory: str | None, complete: bool) -> None:
    """Send worker evidence to the controller and write any requested JSON report."""
    worker_input = getattr(config, "workerinput", None)
    worker_id = worker_input["workerid"] if worker_input is not None else "controller"
    payload = {
        "worker": worker_id, "complete": complete, "lines": result.lines, "notes": result.notes,
        "exercised": result.exercised, "unexercised": result.unexercised,
        "uninstantiated": result.uninstantiated,
        "evidence": [[os.path.relpath(path, root), line, name, owner, flags, *([target] if target else [])]
                     for (path, line, name, target), (owner, flags) in result.evidence.items()],
    }
    worker_output = getattr(config, "workeroutput", None)
    if worker_output is not None:
        worker_output["unused_attrs"] = payload
    if output_directory:
        os.makedirs(output_directory, exist_ok=True)
        with open(os.path.join(output_directory, f"{worker_id}.json"), "w") as stream:
            json.dump(payload, stream)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Finalize the report and enforce the requested failure policy."""
    tracker = session.config.stash.get(_TRACKER, None)
    if tracker is None:
        return
    result = tracker.finish()
    config = session.config
    root = config.stash[_ROOT]
    workers = config.stash[_WORKERS]
    if workers:
        _merge_workers(result, workers, root)
    outdir = config.getoption("--unused-attrs-report-dir")
    is_worker = hasattr(config, "workerinput")
    complete = None not in workers
    if outdir or is_worker:
        _publish_report(config, result, root, outdir, complete)
    if (not is_worker and not exitstatus and (not complete or result.lines)
            and config.getoption("--unused-attrs-fail")):
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: TerminalReporter, exitstatus: int, config: pytest.Config) -> None:
    """Display final or provisional unused-attribute findings."""
    tracker = config.stash.get(_TRACKER, None)
    if tracker is None:
        return
    result = tracker.finish()
    terminalreporter.section("unused attributes")
    if None in config.stash[_WORKERS]:
        terminalreporter.line(
            "Incomplete results: missing worker evidence. Findings are provisional.")
        if not result.lines:
            return
    if config.getoption("verbose", 0) > 0:
        for note in result.notes:
            terminalreporter.line(note)
    if result.lines:
        for line in result.lines:
            terminalreporter.line(line)
    else:
        terminalreporter.line("no never-read attributes found")
    if result.unexercised:
        terminalreporter.line(
            f"note: {len(result.unexercised)} candidate class(es) were never "
            f"exercised; their attributes were not checked")
        if config.getoption("verbose", 0) > 0:
            for name in result.unexercised:
                terminalreporter.line(f"  {name}")
