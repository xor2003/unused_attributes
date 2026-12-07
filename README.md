# Unused attributes

Finds class attributes that are **assigned a value but never read** — dead
state to review for removal.

Unlike static dead-code checkers (vulture, etc.) which can only *guess* at
attribute usage — and get fooled by `getattr`, `self.__dict__` access,
serialization, and same-named attributes on unrelated classes — this tool
works in two stages:

1. **Static pass (AST).** Scans the source tree and enumerates, per class,
   every `self.x = ...` / `cls.x = ...` / class-body attribute write, plus
   provable reads (`self.x` loads, `getattr(self, "x")`, `super().x`,
   `self.__dict__` / `vars(self)` bulk introspection, ...). Attributes
   with known direct reads are excluded from warnings.
2. **Runtime pass.** Runs your program under `sys.monitoring` and patches
   `__getattribute__` and `__setattr__` on candidate classes. Each wrapper
   records the first successful access needed for the report. Call monitoring
   stops once all candidates have been seen unless a factory can create more
   local classes. A read on a subclass counts at the field’s definition site.

## Usage

    unused_attributes <script.py> [script args...]
    python -m unused_attributes <script.py> [script args...]

To get meaningful results the run should exercise the code — typically run
it against your test suite entry point or your app's main script.

Example:

    $ unused_attributes test.py
    /path/test.py:3: W001: in class C attribute 'd' was never read
    /path/test.py:7: W001: in class C attribute 'b' was never read
    /path/test.py:13: W001: in class C attribute 'e' was never read

Options:

* `--root DIR` — analyze a different source tree (default: the script's
  directory, scanned recursively)
* `-v` / `--verbose` — also list candidate classes that were never
  exercised

## Pytest plugin

The package registers a pytest plugin (`pytest11` entry point). Once
installed, run your test suite with:

    pytest --unused-attrs

With pytest-xdist, workers send field evidence to the controller. A read on
any worker clears the finding. The controller applies the failure threshold
after merging all workers.

Findings appear in an `unused attributes` section of the terminal summary.
Options:

* `--unused-attrs-root DIR` — source tree to analyze (default: pytest's
  rootdir)
* `--unused-attrs-fail` — fail the test session when never-read attributes
  are found
* `--unused-attrs-ignore GLOB` — exclude matching attribute names or
  `Class.attribute` names from warnings, verbose notes, JSON evidence and the
  failure threshold. Repeat for multiple patterns. Quote shell globs, e.g.
  `pytest --unused-attrs --unused-attrs-ignore "_framework_*" --unused-attrs-ignore "Model.metadata"`.
  The script runner accepts the same option before the script path.
* `--unused-attrs-exclude-module MODULE` — exclude classes and write sites in a
  module or an entire package. Names are relative to the analysis root. With
  `--unused-attrs-root src`, use `--unused-attrs-exclude-module app.generated`
  for `src/app/generated/`. The script runner also accepts this repeatable
  option. Instance reads from excluded callers still count. Where tracked
  classes have class-level fields, the scanner also checks excluded source
  for attribute reads.
* `--unused-attrs-report-dir DIR` — write worker and controller JSON reports
* `-v` — include unobserved assignments, possible indirect reads and unexercised classes

Without `--unused-attrs` the plugin is completely inert. If the plugin is
not installed, load it explicitly with
`pytest -p unused_attributes.pytest_plugin --unused-attrs` (with the
package on `PYTHONPATH` or installed).

On a real 2834-test project (masm2c) the plugin added ~5% runtime and
reported 56 never-read attributes.

## Requirements & performance

* Python >= 3.12 (uses `sys.monitoring`; no `sys.settrace`)
* A normal `pip install .` builds a pure-Python wheel. To opt into the
  compiled wrappers, install the build dependencies in the target environment
  and disable build isolation:

      python -m pip install setuptools wheel Cython
      python -m pip install --no-build-isolation .
      python -c "from unused_attributes import _hot; print(_hot.__file__)"

  Check the loaded path from outside the checkout. A native extension ends
  in `.so` or `.pyd`.

For a few fields managed by a framework, use `--unused-attrs-ignore` to keep
checking the rest of each class. Attribute ignores filter the report after
tracking, so they save little runtime. For generated or vendored packages, use
`--unused-attrs-exclude-module` to reduce class discovery and instrumentation.
Set `--unused-attrs-root` to the source directory you want to analyze.

Pytest caches per-file static analysis in its cache directory. File contents,
the Python version and the analyzer implementation determine reuse. Runtime
reads and writes are collected anew on every run. `pytest --cache-clear`
forces a fresh scan and `-p no:cacheprovider` disables the cache.

One project reported 8.4% overhead with Python wrappers and 7.2% with
Cython, a 1.1% reduction in total instrumented time. On CPython 3.12.3,
a CLI workload of 500,000 `obj.value += 1` operations took 0.062 s
untracked, 0.559 s with Python wrappers and 0.433 s with Cython
(medians of seven runs per configuration, including startup).
The benefit depends on how much time the workload spends accessing
instrumented attributes.

## Development

    pip install -e .[dev]        # pytest, ruff, mypy, lizard

CI also checks workflow expressions with actionlint, validates pyproject metadata,
builds a wheel from the source distribution, and checks the wheel contents
and rendering of the package description before testing an installed wheel.

Run the source checks locally:

    ruff check .                 # style + correctness
    mypy                         # type checking (config in pyproject.toml)
    lizard unused_attributes/ tests/ test.py -x"*_hot.c"   # complexity
    npx basta .                  # dead code (JS/TS/Python/Rust engine)

## Caveats

* **Coverage matters.** "Never read during this run" ≠ "never read".
  Attributes in unexercised code paths may be falsely reported; classes
  that are never instantiated are listed as notes instead.
* W001 requires a successful instance write or an observed class binding on
  an exercised class. Reading an instance dictionary or requesting a pickle
  state hook marks unread fields on that class as possible indirect reads.
* Reads that bypass `__getattribute__` are invisible: `obj.__dict__["x"]`,
  `vars(obj)`, `pickle`/`copyreg` `__reduce__` internals. The static pass
  recognizes common bulk-introspection patterns. A reported field may still
  have consumers outside the instrumented run.
* Instances created without ever calling a Python method (e.g.
  unpickled data bags that are only poked at from outside) may be missed.
