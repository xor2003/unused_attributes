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

Source discovery includes `.py` files and extensionless files with a Python
shebang. Extensionless scripts work with the same CLI.

To get meaningful results the run should exercise the code — typically run
it against your test suite entry point or your app's main script.

Example:

    $ unused_attributes test.py
    /path/test.py:8: V101: in class Example attribute 'class_default' was never read
    /path/test.py:14: V101: in class Example attribute 'unread_value' was never read
    /path/test.py:20: V101: in class Example attribute 'external_value' was never read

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
after merging all workers. If a worker exits without reporting, the controller
still shows provisional findings from available evidence and sets `complete` to
`false` in its JSON report. With `--unused-attrs-fail`, missing worker evidence fails the check
even if pytest otherwise returns success.

Findings appear in an `unused attributes` section of the terminal summary.
Options:

* `--unused-attrs-root DIR` — source tree to analyze (default: pytest's
  rootdir)
* `--unused-attrs-fail` — fail the test session when never-read attributes
  are found
* `--unused-attrs-exclude-module REGEX` — exclude modules whose dotted names
  match a Python regex search. Names are relative to the analysis root.
  For tests, use `--unused-attrs-exclude-module '(^|\.)(tests(\.|$)|test_)'`.
  For a package, use `--unused-attrs-exclude-module '^app\.generated(\.|$)'`.
  The script runner also accepts this repeatable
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

Add `# noqa: V101` on the assignment line reported by the checker to
suppress a framework-managed field. `V101` is Vulture’s unused-attribute
code. Deadcode’s `# noqa: DC05` and plain
`# noqa` also suppress it.
Use module regexes to reduce discovery and instrumentation for whole packages.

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

    pip install -e .[dev]        # pytest, Ruff, ty, Lizard

CI also checks workflow expressions with actionlint, validates pyproject metadata,
builds a wheel from the source distribution, and checks the wheel contents
and rendering of the package description before testing an installed wheel.

Use a docstring for every module, class and explicit function, including
private helpers, nested callbacks and tests. Keep each class responsible for
one part of the workflow and each function focused on one operation. Choose
names that describe the data or role, especially where evidence is collected
or merged. Lizard enforces the complexity limit. Whether a definition has one
responsibility and its names read clearly are code-review checks.

Run the source checks locally:

    ruff check .                 # style + correctness
    python tools/check_docstrings.py
    ty check --error-on-warning  # type checking
    lizard -C 15 -i 0 unused_attributes/ tests/ tools/ setup.py test.py -x"*_hot.c"   # complexity
    npx --yes basta@0.3.0 --exit-code 1 .                  # dead code (JS/TS/Python/Rust engine)

## Caveats

* **Coverage matters.** "Never read during this run" ≠ "never read".
  Attributes in unexercised code paths may be falsely reported; classes
  that are never instantiated are listed as notes instead.
* V101 requires a successful instance write or an observed class binding on
  an exercised class. For supported classmethod assignments, the checker
  records the completed write on the receiver class even if the binding is
  later deleted. Reading an instance dictionary or requesting a pickle
  state hook marks unread fields on that class as possible indirect reads.
* Reads that bypass `__getattribute__` are invisible: `obj.__dict__["x"]`,
  `vars(obj)`, `pickle`/`copyreg` `__reduce__` internals. The static pass
  recognizes common bulk-introspection patterns. A reported field may still
  have consumers outside the instrumented run.
* Instances created without ever calling a Python method (e.g.
  unpickled data bags that are only poked at from outside) may be missed.
