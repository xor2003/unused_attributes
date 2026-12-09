"""Exercise the command-line analyzer and pytest integration with isolated programs."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Never

import pytest

PKG = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_tool(script_dir: Path, script: str="prog.py", *extra: str) -> subprocess.CompletedProcess[str]:
    """Run the CLI in the fixture directory with this checkout on the import path."""
    env = dict(os.environ)
    env["PYTHONPATH"] = PKG + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "unused_attributes", script, *extra],
        cwd=script_dir, env=env, capture_output=True, text=True,
        check=False)
    return proc


def write(tmp_path: Path, name: str, source: str) -> Path:
    """Create a dedented test program and return its path."""
    path = tmp_path / name
    path.write_text(textwrap.dedent(source))
    return path


def warnings_of(proc: subprocess.CompletedProcess[str]) -> list[str]:
    """Extract unused-attribute diagnostics from subprocess output."""
    return [l for l in proc.stdout.splitlines() if "V101" in l]


def test_basic(tmp_path: Path) -> None:
    """Check that initialized but unread fields produce a diagnostic."""
    write(tmp_path, "prog.py", """\
        class C:
            def __init__(self):
                self.used = 0
                self.dead = 1

        c = C()
        print(c.used)
        """)
    out = warnings_of(run_tool(tmp_path))
    assert len(out) == 1
    assert "attribute 'dead' was never read" in out[0]
    assert "'used'" not in out[0]


def test_external_write_and_getattr(tmp_path: Path) -> None:
    """Track external assignments while recognizing a read through getattr."""
    write(tmp_path, "prog.py", """\
        class C:
            def __init__(self):
                self.a = 0

        c = C()
        c.extra = 5                # dynamic attr, never read
        print(getattr(c, "a"))     # dynamic read of a
        """)
    out = warnings_of(run_tool(tmp_path))
    assert len(out) == 1
    assert "'extra'" in out[0]


def test_subclass_aggregation(tmp_path: Path) -> None:
    """Merge inherited field evidence between base and subclass instances."""
    write(tmp_path, "prog.py", """\
        class A:
            def __init__(self):
                self.x = 1
                self.y = 2

        class Sub(A):
            def __init__(self):
                super().__init__()
                self.extra = 9

        a = A()
        print(a.x)                 # read on A instance -> used everywhere
        s = Sub()
        """)
    out = warnings_of(run_tool(tmp_path))
    names = [l for l in out]
    assert any("'y'" in l and "class A" in l for l in names)
    assert any("'extra'" in l and "class Sub" in l for l in names)
    # x was read on the A instance: not reported under Sub either
    assert not any("'x'" in l for l in names)
    # each attribute reported once
    assert len(names) == 2


def test_static_and_classmethod(tmp_path: Path) -> None:
    """Keep writes in uncalled constructors unreported after class and static calls."""
    write(tmp_path, "prog.py", """\
        class Sm:
            def __init__(self):
                self.s1 = 1
            @staticmethod
            def make():
                return 42

        class Cm:
            def __init__(self):
                self.c1 = 1
            @classmethod
            def build(cls):
                return cls

        Sm.make()
        Cm.build()
        """)
    out = warnings_of(run_tool(tmp_path))
    assert out == []


def test_imported_module(tmp_path: Path) -> None:
    """Instrument candidate classes from imported modules."""
    write(tmp_path, "helper.py", """\
        class H:
            def __init__(self):
                self.live = 1
                self.dead = 2
            def use(self):
                return self.live
        """)
    write(tmp_path, "prog.py", """\
        import helper
        h = helper.H()
        h.use()
        """)
    out = warnings_of(run_tool(tmp_path))
    assert len(out) == 1
    assert "'dead'" in out[0] and "class H" in out[0]


def test_dict_introspection_suppresses(tmp_path: Path) -> None:
    """Avoid unused warnings when runtime inspection reads an object's dictionary."""
    write(tmp_path, "prog.py", """\
        class C:
            def __init__(self):
                self.a = 0
                self.b = 1
            def dump(self):
                return dict(self.__dict__)

        c = C()
        c.dump()
        """)
    out = warnings_of(run_tool(tmp_path))
    assert out == []


def test_main_guard_and_script_args(tmp_path: Path) -> None:
    """Preserve the script's main guard and command-line arguments."""
    write(tmp_path, "prog.py", """\
        import sys
        class C:
            def __init__(self):
                self.dead = 1
        if __name__ == "__main__":
            assert sys.argv[1] == "hello"
            C()
        """)
    proc = run_tool(tmp_path, "prog.py", "hello")
    out = warnings_of(proc)
    assert len(out) == 1 and "'dead'" in out[0]


def test_never_instantiated_not_reported(tmp_path: Path) -> None:
    """Keep fields on uninstantiated classes out of the warning report."""
    write(tmp_path, "prog.py", """\
        class N:
            def __init__(self):
                self.n1 = 1
        print("done")
        """)
    proc = run_tool(tmp_path, "prog.py", "-v")
    assert warnings_of(proc) == []
    assert "never exercised" in proc.stderr


def test_local_class(tmp_path: Path) -> None:
    """Instrument instances of classes created inside functions."""
    write(tmp_path, "prog.py", """\
        def make():
            class L:
                def __init__(self):
                    self.dead = 1
                    self.live = 2
                def use(self):
                    return self.live
            return L()
        o = make()
        o.use()
        """)
    out = warnings_of(run_tool(tmp_path))
    assert len(out) == 1
    assert "'dead'" in out[0] and "class make.<locals>.L" in out[0]


def run_pytest(script_dir: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    """Run pytest with this checkout's plugin and the fixture directory as its root."""
    env = dict(os.environ)
    env["PYTHONPATH"] = PKG + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--rootdir", str(script_dir),
         "-p", "unused_attributes.pytest_plugin",
         "-p", "no:cacheprovider", *extra],
        cwd=script_dir, env=env, capture_output=True, text=True,
        check=False)


def test_pytest_plugin(tmp_path: Path) -> None:
    """Show unused attributes in pytest's terminal summary."""
    write(tmp_path, "app.py", """\
        class A:
            def __init__(self):
                self.live = 1
                self.dead = 2
            def use(self):
                return self.live
        """)
    write(tmp_path, "test_app.py", """\
        import app
        def test_it():
            a = app.A()
            assert a.use() == 1
        """)
    proc = run_pytest(tmp_path, "--unused-attrs")
    assert proc.returncode == 0, proc.stderr
    assert "unused attributes" in proc.stdout
    assert "attribute 'dead' was never read" in proc.stdout
    assert "'live'" not in proc.stdout


def test_pytest_plugin_fail_flag(tmp_path: Path) -> None:
    """Return a failing pytest status when strict mode finds an unused attribute."""
    write(tmp_path, "app.py", """\
        class A:
            def __init__(self):
                self.dead = 2
        """)
    write(tmp_path, "test_app.py", """\
        import app
        def test_it():
            app.A()
        """)
    proc = run_pytest(tmp_path, "--unused-attrs", "--unused-attrs-fail")
    assert proc.returncode != 0
    assert "attribute 'dead' was never read" in proc.stdout


def test_pytest_plugin_off_by_default(tmp_path: Path) -> None:
    """Keep the pytest plugin inert unless explicitly enabled."""
    write(tmp_path, "app.py", """\
        class A:
            def __init__(self):
                self.dead = 2
        """)
    write(tmp_path, "test_app.py", "def test_it(): pass\n")
    proc = run_pytest(tmp_path)
    assert proc.returncode == 0
    assert "unused attributes" not in proc.stdout


def test_slots_and_dataclass(tmp_path: Path) -> None:
    """Track slotted attributes and recognize dataclass serialization reads."""
    write(tmp_path, "prog.py", """\
        from dataclasses import dataclass, asdict

        class S:
            __slots__ = ("a", "b")
            def __init__(self):
                self.a = 1
                self.b = 2
            def use(self):
                return self.b

        @dataclass
        class D:
            x: int = 0
            y: int = 0

        s = S()
        s.use()
        d = D(1, 2)
        asdict(d)               # bulk read -> both fields used
        """)
    out = warnings_of(run_tool(tmp_path))
    assert len(out) == 1
    assert "'a'" in out[0] and "class S" in out[0]

def test_write_evidence_and_indirect_access(tmp_path: Path) -> None:
    """Distinguish observed writes, unread fields, and indirect access."""
    script = write(tmp_path, "prog.py", """\
        import pickle
        from dataclasses import dataclass

        class C:
            def __init__(self, optional=False):
                self.payload = 1
                if optional:
                    self.conditional = 1

        @dataclass(frozen=True)
        class Frozen:
            value: int

        class Serialized:
            def __init__(self):
                self.saved = 2

        assert Frozen(1).value == 1
        assert vars(C())["payload"] == 1
        pickle.dumps(Serialized())
        """)
    proc = subprocess.run([sys.executable, "-m", "unused_attributes", "-v", str(script)],
                          capture_output=True, text=True, check=True)
    assert not warnings_of(proc)
    assert "'conditional': write unobserved" in proc.stderr
    assert "'payload': possible indirect read" in proc.stderr
    assert "'saved': possible indirect read" in proc.stderr


def test_xdist_merges_field_evidence(tmp_path: Path) -> None:
    """Merge cross-worker reads before reporting a field as unused."""
    pytest.importorskip("xdist")
    write(tmp_path, "app.py", """\
        class A:
            def __init__(self):
                self.value = 4
        """)
    write(tmp_path, "test_app.py", """\
        from app import A
        def test_write():
            A()
        def test_read():
            assert A().value == 4
        """)
    options = ("--unused-attrs", "--unused-attrs-fail")
    for args in [(), ("-n", "2")]:
        proc = run_pytest(tmp_path, *options, *args)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not warnings_of(proc)
    with (tmp_path / "app.py").open("a") as fh:
        fh.write("        self.dead = 1\n")
    for args in [(), ("-n", "2")]:
        proc = run_pytest(tmp_path, *options, *args)
        assert proc.returncode == 1, proc.stdout + proc.stderr
        findings = warnings_of(proc)
        assert len(findings) == 1 and "'dead'" in findings[0]


def test_local_factory_repeated_and_failed_access(tmp_path: Path) -> None:
    """Handle repeated local class creation and failed attribute assignments."""
    write(tmp_path, "prog.py", """\
        def make():
            class Local:
                __slots__ = ("live", "dead")
                def __init__(self):
                    self.dead = self.live = 1
                    try:
                        self.rejected = 1
                    except AttributeError:
                        pass
            return Local()

        make()
        second = make()
        type(second).runtime_marker = True
        assert second.live == 1
        """)
    proc = run_tool(tmp_path)
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 1 and "'dead'" in findings[0]

@pytest.mark.parametrize("parallel", [False, True])
def test_ignore_framework_fields(tmp_path: Path, parallel: bool) -> None:
    """Apply framework field suppressions in serial and distributed pytest runs."""
    if parallel:
        pytest.importorskip("xdist")
    write(tmp_path, "app.py", """\
        class Model:
            def __init__(self):
                self._framework_state = 1  # noqa
                self.metadata = 2  # noqa: V101, F841
        class Other:
            def __init__(self):
                self.metadata = 3  # noqa: F841
        """)
    write(tmp_path, "test_app.py", """\
        from app import Model, Other
        def test_models():
            Model()
            Other()
        """)
    args = ["--unused-attrs", "--unused-attrs-fail"]
    if parallel:
        args.extend(["-n", "2"])
    proc = run_pytest(tmp_path, *args)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 1 and "class Other attribute 'metadata'" in findings[0]
    reports = tmp_path / "reports"
    app = tmp_path / "app.py"
    app.write_text(app.read_text().replace("3  # noqa: F841", "3  # noqa: V101"))
    proc = run_pytest(tmp_path, *args,
                      "--unused-attrs-report-dir", str(reports))
    assert proc.returncode == 0, proc.stdout + proc.stderr

    summary = json.loads((reports / "controller.json").read_text())
    assert summary["lines"] == summary["notes"] == summary["evidence"] == []


def test_script_ignore(tmp_path: Path) -> None:
    """Honor suppression comments in CLI script mode."""
    script = write(tmp_path, "prog.py", """\
        class Model:
            def __init__(self):
                self.framework = 1  # noqa: DC05
                self.dead = "# noqa: V101"
        Model()
        """)
    proc = run_tool(tmp_path, str(script))
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 1 and "'dead'" in findings[0]


def test_exclude_module_keeps_external_reads(tmp_path: Path) -> None:
    """Preserve read evidence when a source module is excluded from instrumentation."""
    pkg = tmp_path / "generated"
    pkg.mkdir()
    write(pkg, "__init__.py", "")
    write(pkg, "model.py", """\
        class Generated:
            def __init__(self):
                self.unused = 1
        def consume(obj):
            obj.external_write = 3
            return obj.live + type(obj).default
        """)
    write(tmp_path, "generated_extra.py", """\
        class Neighbor:
            def __init__(self):
                self.keep = 1
        """)
    write(tmp_path, "prog.py", """\
        from generated.model import Generated, consume
        from generated_extra import Neighbor
        class Item:
            default = 2
            def __init__(self):
                self.live = 1
                self.dead = 1
        Generated()
        assert "__getattribute__" not in vars(Generated)
        Neighbor()
        assert consume(Item()) == 3
        """)
    proc = run_tool(tmp_path, "--unused-attrs-exclude-module", r"^generated(?:\.|$)", "prog.py")
    assert proc.returncode == 0, proc.stderr
    lines = warnings_of(proc)
    assert len(lines) == 2
    assert any("attribute 'dead'" in line for line in lines)
    assert any("attribute 'keep'" in line for line in lines)


def test_static_cache_uses_content_and_recovers_from_corruption(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalidate the source cache on content changes and recover from invalid JSON."""
    from unused_attributes import _static

    path = write(tmp_path, "app.py", "class A:\n    value = 1\n")
    cache = _static.prepare_cache(tmp_path / "cache")
    root = str(tmp_path)
    original = _static.analyze(root, cache_dir=cache)
    with monkeypatch.context() as patch:
        def unexpected_parse(*args: object, **kwargs: object) -> Never:
            """Fail if the scanner parses a file with valid cached data."""
            pytest.fail("cached source was parsed again")
        patch.setattr(_static.ast, "parse", unexpected_parse)
        assert _static.analyze(root, cache_dir=cache) == original
    stat = path.stat()
    path.write_text(path.read_text().replace("value", "other"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    refreshed = _static.analyze(root, cache_dir=cache)
    assert refreshed != original
    assert refreshed == _static.analyze(root)
    next(cache.iterdir()).write_bytes(b"{")
    assert _static.analyze(root, cache_dir=cache) == refreshed

def test_pytest_module_regex(tmp_path: Path) -> None:
    """Filter test modules by regex and report invalid patterns as usage errors."""
    write(tmp_path, "test_example.py", """\
        class TestState:
            __test__ = False
            def __init__(self):
                self.dead = 1

        def test_state():
            TestState()
        """)
    proc = run_pytest(tmp_path, "--unused-attrs", "--unused-attrs-exclude-module",
                      r"(^|\.)(tests(\.|$)|test_)")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert not warnings_of(proc)
    proc = run_pytest(tmp_path, "--unused-attrs", "--unused-attrs-exclude-module", "[")
    assert proc.returncode == pytest.ExitCode.USAGE_ERROR
    assert "invalid module exclusion regex" in proc.stderr


@pytest.mark.parametrize("slots", [False, True])
def test_frozen_dataclass_initialized_fields(tmp_path: Path, slots: bool) -> None:
    """Track stored fields while preserving regular and slotted dataclass freezing."""
    write(tmp_path, "prog.py", f"""\
        from __future__ import annotations
        from dataclasses import dataclass, field, FrozenInstanceError, InitVar

        @dataclass(frozen=True, slots={slots})
        class Item:
            live: int
            dead: int
            deferred: int = field(init=False)
            temporary: InitVar[int] = 0

        obj = Item(1, 2)
        assert obj.live == 1
        try:
            obj.dead = 3
        except FrozenInstanceError:
            pass
        else:
            raise AssertionError("frozen field became writable")
        """)
    proc = run_tool(tmp_path)
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 1
    assert "attribute 'dead'" in findings[0]


def test_distinct_classes_with_same_method_qualname(tmp_path: Path) -> None:
    """Resolve same-named methods using their source module."""
    for module in ("first", "second"):
        write(tmp_path, f"{module}.py", """\
            class Item:
                dead = 1
                @staticmethod
                def touch():
                    pass
            """)
    script = write(tmp_path, "prog.py", """\
        import first
        import second
        from unused_attributes import Tracker, analyze

        class Pending:
            unused = 1

        tracker = Tracker(analyze("."))
        tracker.start()
        second.Item.touch()
        """)
    env = dict(os.environ, PYTHONPATH=PKG)
    proc = subprocess.run([sys.executable, str(script)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, check=True)
    findings = warnings_of(proc)
    assert len(findings) == 1 and "second.py:" in findings[0]


def test_xdist_crash_preserves_partial_evidence(tmp_path: Path) -> None:
    """Preserve provisional evidence from surviving workers after a runtime crash."""
    pytest.importorskip("xdist")
    write(tmp_path, "app.py", """\
        class Item:
            def __init__(self):
                self.dead = 1
        """)
    write(tmp_path, "test_app.py", """\
        import os
        from pathlib import Path
        import time
        from app import Item

        def test_crash():
            deadline = time.monotonic() + 10
            while not Path("observed").exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            os._exit(7)

        def test_observe():
            Item()
            Path("observed").touch()
        """)
    reports = tmp_path / "reports"
    proc = run_pytest(tmp_path, "-n", "2", "--max-worker-restart=0",
                      "--unused-attrs", "--unused-attrs-fail",
                      "--unused-attrs-report-dir", str(reports))
    assert proc.returncode == pytest.ExitCode.TESTS_FAILED, proc.stdout + proc.stderr
    assert "Findings are provisional" in proc.stdout
    assert "attribute 'dead'" in proc.stdout
    report = json.loads((reports / "controller.json").read_text())
    assert report["complete"] is False
    assert any(row[2] == "dead" for row in report["evidence"])


def test_xdist_collection_crash_fails_incomplete_check(tmp_path: Path) -> None:
    """Fail strict mode when a worker crashes during test collection."""
    pytest.importorskip("xdist")
    write(tmp_path, "test_app.py", """\
        import os

        if os.getenv("PYTEST_XDIST_WORKER") == "gw0":
            os._exit(7)

        def test_ok():
            pass
        """)
    proc = run_pytest(tmp_path, "-n", "2", "--max-worker-restart=0",
                      "--unused-attrs", "--unused-attrs-fail")
    assert proc.returncode != 0, proc.stdout + proc.stderr
    assert "Incomplete results: missing worker evidence" in proc.stdout
    assert "INTERNALERROR" not in proc.stdout + proc.stderr

def test_excluded_test_class_write_does_not_fail_scan(tmp_path: Path) -> None:
    """Ignore test-only class bindings created from an excluded module."""
    write(tmp_path, "app.py", """\
        class Registry:
            def __init__(self):
                self.live = 1
        """)
    write(tmp_path, "test_app.py", """\
        from app import Registry

        def test_registry():
            Registry.test_marker = True
            assert vars(Registry())["live"] == 1
        """)
    proc = run_pytest(tmp_path, "--unused-attrs", "--unused-attrs-fail",
                      "--unused-attrs-exclude-module", "^test_")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "1 passed" in proc.stdout
    assert not warnings_of(proc)


@pytest.mark.parametrize("shebang", ["#!/usr/bin/python3", "#!/usr/bin/env -S python3 -u"])
def test_classmethod_writes_in_extensionless_script(tmp_path: Path, shebang: str) -> None:
    """Track classmethod writes in scripts discovered through their shebang."""
    write(tmp_path, "runner", shebang + "\n" + textwrap.dedent("""\
        class Registry:
            @classmethod
            def configure(cls, optional=False):
                cls.dead = 1
                cls.live = 2
                setattr(cls, "also_dead", 3)
                if optional:
                    cls.unwritten = 4

        Registry.configure()
        assert Registry.live == 2
        """))
    write(tmp_path, "shell-tool", "#!/bin/sh\nclass Wrong:\n    dead = 1\n")
    proc = run_tool(tmp_path, "--verbose", "runner")
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 2
    assert any("runner:" in line and "attribute 'dead'" in line for line in findings)
    assert any("attribute 'also_dead'" in line for line in findings)
    assert "'unwritten': write unobserved" in proc.stderr
    assert "shell-tool" not in proc.stderr


def test_classmethod_write_evidence_survives_delete_and_caches(tmp_path: Path) -> None:
    """Confirm successful classmethod writes through caches and after later deletion."""
    write(tmp_path, "prog.py", """\
        import asyncio
        import builtins
        from functools import lru_cache

        class Guard(type):
            def __setattr__(cls, name, value):
                if name == "refused":
                    raise ValueError(name)
                super().__setattr__(name, value)

        class Base(metaclass=Guard):
            @classmethod
            @lru_cache(typed=True)
            def configure(cls, enabled):
                if not enabled:
                    return
                try:
                    cls.refused = 0
                except ValueError:
                    pass
                cls.persisted = 1
                builtins.setattr(cls, "__literal", 2)

            @classmethod
            async def configure_async(cls):
                cls.async_result = 3

        class First(Base):
            pass

        class Second(Base):
            pass

        First.configure(True)
        First.configure(True)
        Second.configure(False)
        type.__setattr__(Second, "refused", 9)
        delattr(First, "persisted")
        asyncio.run(First.configure_async())
        assert "__literal" in vars(First)
        """)
    proc = run_tool(tmp_path)
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 3
    for name in ("persisted", "__literal", "async_result"):
        assert any(f"class First attribute '{name}'" in line for line in findings)


def test_noqa_on_later_assignment_propagates_only_that_attribute(tmp_path: Path) -> None:
    """Propagate a later suppression without hiding unrelated attributes."""
    write(tmp_path, "prog.py", """\
        class Item:
            def __init__(self):
                self.kept = self.ignored = 1
                self.ignored = 2  # noqa: V101

        Item()
        """)
    proc = run_tool(tmp_path)
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 1 and "attribute 'kept'" in findings[0]


def test_unfrozen_initvar_default_is_not_an_attribute_write(tmp_path: Path) -> None:
    """Exclude initialization-only arguments of unfrozen dataclasses."""
    write(tmp_path, "prog.py", """\
        from __future__ import annotations
        from dataclasses import InitVar, dataclass

        @dataclass
        class Item:
            temporary: InitVar[int] = 2
            dead: int = 1

            def __post_init__(self, temporary):
                assert temporary == 2

        Item()
        """)
    proc = run_tool(tmp_path)
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 1 and "attribute 'dead'" in findings[0]


def test_identical_classmethod_code_in_different_modules(tmp_path: Path) -> None:
    """Separate bytecode-identical classmethods by their code object and source."""
    for module in ("first", "second"):
        write(tmp_path, f"{module}.py", """\
            class Item:
                @classmethod
                def configure(cls):
                    cls.dead = 1
            """)
    write(tmp_path, "prog.py", """\
        import first
        import second

        first.Item.configure()
        second.Item.configure()
        """)
    proc = run_tool(tmp_path)
    assert proc.returncode == 0, proc.stderr
    findings = warnings_of(proc)
    assert len(findings) == 2
    assert any("first.py:" in line for line in findings)
    assert any("second.py:" in line for line in findings)


def test_warm_cache_preserves_assignment_suppressions_and_excluded_reads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore cached suppressions and read evidence without parsing again."""
    from unused_attributes import _static

    write(tmp_path, "app.py", """\
        class Item:
            class_value = 1
            @classmethod
            def configure(cls):
                cls.ignored = 1
                cls.ignored = 2  # noqa: V101
        """)
    write(tmp_path, "external.py", "from app import Item\nprint(Item.class_value)\n")
    cache = _static.prepare_cache(tmp_path / "cache")
    excluded = ("^external$",)
    cold = _static.analyze(str(tmp_path), cache_dir=cache, exclude_modules=excluded)

    def unexpected_parse(*args: object, **kwargs: object) -> Never:
        """Fail if the scanner parses a file with valid cached data."""
        pytest.fail("cached source was parsed again")
    monkeypatch.setattr(_static.ast, "parse", unexpected_parse)
    warm = _static.analyze(str(tmp_path), cache_dir=cache, exclude_modules=excluded)
    assert cold == warm
    assert any(name == "ignored" for _, _, name in warm.suppressed_attributes)
    assert "class_value" in warm.classes["app"]["Item"].statically_read
