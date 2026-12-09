"""Static (AST) analysis for unused_attributes.

Enumerates, per class:
  * attributes that are *written*      (self.x = ..., cls.x = ..., class-level x = ...)
  * attributes that are provably *read* (self.x loads, getattr(self, 'x'), super().x,
                                         self.__dict__ / vars(self) bulk introspection)

The runtime pass then only has to verify the remaining candidates.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sys
import tempfile
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any

_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".tox", ".nox", ".venv", "venv", "env",
    "__pycache__", "node_modules", "site-packages", "dist", "build",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".eggs",
}

_BULK_INTROSPECTION = {
    "vars", "dir", "asdict", "astuple", "fields", "getmembers",
    "getmembers_static", "is_dataclass", "model_dump", "dict",
}


def _mangle(class_name: str, attr: str) -> str:
    """Reproduce Python's __attr -> _Class__attr name mangling."""
    if attr.startswith("__") and not attr.endswith("__"):
        return f"_{class_name.lstrip('_')}{attr}"
    return attr


@dataclass
class AttrSite:
    """Describe the source location and assignment kind for an attribute."""
    file: str
    line: int
    display: str          # attribute name as written in the source
    class_level: bool = False
    classmethod_write: bool = False


@dataclass
class ClassInfo:
    """Collect the static facts used to instrument one class definition."""
    module: str
    qualname: str
    file: str
    line: int
    written: dict[str, AttrSite] = field(default_factory=dict)  # key: mangled name
    statically_read: set[str] = field(default_factory=set)      # mangled names
    method_qualnames: set[str] = field(default_factory=set)
    bulk_introspected: bool = False  # vars(self) / self.__dict__ / asdict(self) seen
    is_dataclass: bool = False
    class_writes: dict[str, list[tuple[int, int, str, bool]]] = field(default_factory=dict)
    write_lines: dict[str, set[int]] = field(default_factory=dict, compare=False)

    @property
    def key(self) -> tuple[str, str]:
        """Return the module and qualified name of this class definition."""
        return (self.module, self.qualname)


@dataclass
class Analysis:
    """Store the candidate classes, reads, and exclusions for a source tree."""
    root: str = ""
    classes: dict[str, dict[str, ClassInfo]] = field(default_factory=dict)
    global_attr_reads: set[str] = field(default_factory=set)
    suppressed_sites: set[tuple[str, int]] = field(default_factory=set)
    suppressed_attributes: set[tuple[str, int, str]] = field(default_factory=set)
    excluded_files: set[str] = field(default_factory=set)

    def candidates(self) -> dict[tuple[str, str], ClassInfo]:
        """Classes that have at least one written attribute."""
        out = {}
        for module_classes in self.classes.values():
            for info in module_classes.values():
                if info.written:
                    out[info.key] = info
        return out


ClassWrite = tuple[int, int, str, bool]
CacheRow = tuple[str, int, list[tuple[str, int, str, bool, bool]], list[str],
                 list[str], bool, bool, dict[str, list[ClassWrite]]]
FileFacts = tuple[dict[str, ClassInfo], set[str], set[int], set[tuple[int, str]]]


class _Visitor(ast.NodeVisitor):
    """Collect attribute facts while tracking lexical class and function scopes."""
    def __init__(self, module: str, filename: str) -> None:
        """Initialize the visitor at the source module's outermost scope."""
        self.module = module
        self.filename = filename
        # scope stack entries: dict(kind='module'|'class'|'func', name=..., ...)
        self.stack: list[dict] = [{"kind": "module", "name": module,
                                   "self_name": None, "self_owner": None}]
        self.qual_parts: list[str] = []
        self.classes: dict[str, ClassInfo] = {}
        self.global_reads: set[str] = set()
        self.comp_depth = 0

    # ---- scope helpers -------------------------------------------------

    def _scope(self) -> dict[str, Any]:
        """Return the current lexical scope."""
        return self.stack[-1]

    def _push(self, kind: str, name: str, *,
              is_method: bool = False, first_arg: str | None = None) -> str:
        """Enter a scope and compute its runtime-style qualified name."""
        if self.stack[-1]["kind"] == "func":
            self.qual_parts.append("<locals>")
        self.qual_parts.append(name)
        qualname = ".".join(self.qual_parts)
        if kind == "func":
            if is_method:
                self_name, self_owner = first_arg, self._enclosing_class()
            else:
                self_name = self.stack[-1]["self_name"]
                self_owner = self.stack[-1]["self_owner"]
        else:
            self_name = self_owner = None
        self.stack.append({"kind": kind, "name": name, "qualname": qualname,
                           "self_name": self_name, "self_owner": self_owner})
        return qualname

    def _pop(self) -> None:
        """Leave the current scope and remove its qualified-name components."""
        self.stack.pop()
        self.qual_parts.pop()
        if self.qual_parts and self.qual_parts[-1] == "<locals>":
            self.qual_parts.pop()

    def _enclosing_class(self) -> str | None:
        """Find the nearest class scope for a method receiver."""
        for scope in reversed(self.stack):
            if scope["kind"] == "class":
                return scope["qualname"]
        return None

    def _self(self) -> tuple[str | None, str | None]:
        """(first-arg name, owner class qualname) of the enclosing method."""
        return self._scope()["self_name"], self._scope()["self_owner"]

    def _class_info(self, qualname: str) -> ClassInfo:
        """Retrieve the facts collected for the given class."""
        return self.classes[qualname]

    # ---- attribute recording -------------------------------------------

    def _record_write(self, qualname: str, attr: str, node: ast.expr | ast.AnnAssign, class_level: bool, *,
                      classmethod_write: bool = False, literal: bool = False) -> None:
        """Store a write site and remember its line for inline suppression."""
        info = self._class_info(qualname)
        mangled = attr if literal else _mangle(info.qualname.rsplit(".", 1)[-1], attr)
        info.write_lines.setdefault(mangled, set()).add(node.lineno)
        if classmethod_write:
            info.class_writes.setdefault(self._scope()["qualname"], []).append(
                (node.lineno, node.col_offset, mangled, literal))
        info.written.setdefault(
            mangled, AttrSite(self.filename, node.lineno, attr, class_level, classmethod_write))

    def _record_read(self, qualname: str, attr: str) -> None:
        """Record a source-level read against its owning class."""
        info = self._class_info(qualname)
        self.statically_read_add(info, attr)

    @staticmethod
    def statically_read_add(info: ClassInfo, attr: str) -> None:
        """Record a read using the runtime spelling of private attribute names."""
        mangled = _mangle(info.qualname.rsplit(".", 1)[-1], attr)
        info.statically_read.add(mangled)

    def _is_self_name(self, node: ast.AST, self_name: str | None) -> bool:
        """Check whether a node refers directly to the current method receiver."""
        return (self_name is not None
                and isinstance(node, ast.Name) and node.id == self_name)

    def _const_str(self, node: ast.AST) -> str | None:
        """Extract a literal string from an AST node when available."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        return None

    # ---- visitors -------------------------------------------------------

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Visit a class with a fresh scope and detect dataclass declarations."""
        for expr in node.decorator_list + node.bases:
            self.visit(expr)
        for kw in node.keywords:
            self.visit(kw)
        qualname = self._push("class", node.name)
        info = ClassInfo(
            module=self.module, qualname=qualname,
            file=self.filename, line=node.lineno)
        info.is_dataclass = "dataclass" in self._decorator_names(node)
        self.classes[qualname] = info
        for stmt in node.body:
            self.visit(stmt)
        self._pop()

    def _decorator_names(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
        """Collect the simple names of decorators relevant to scope and field detection."""
        names = set()
        for dec in getattr(node, "decorator_list", []):
            target = dec.func if isinstance(dec, ast.Call) else dec
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, ast.Attribute):
                names.add(target.attr)
        return names

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Visit a synchronous function with its own receiver scope."""
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Visit an asynchronous function with its own receiver scope."""
        self._visit_function(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        """Visit a lambda without treating its parameters as method receivers."""
        self._push("func", "<lambda>")
        self.visit(node.body)
        self._pop()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        """Associate the body with its class and receiver when applicable."""
        decs = self._decorator_names(node)
        is_method = self.stack[-1]["kind"] == "class" and "staticmethod" not in decs
        first_arg = None
        if is_method:
            pos = list(node.args.posonlyargs) + list(node.args.args)
            if pos:
                first_arg = pos[0].arg
        in_class = self.stack[-1]["kind"] == "class"
        self._push("func", node.name, is_method=is_method, first_arg=first_arg)
        self.stack[-1]["is_classmethod"] = "classmethod" in decs
        if in_class:
            owner = self._enclosing_class()
            if owner is not None:
                # Static and unbound calls may have no matching receiver.
                self._class_info(owner).method_qualnames.add(
                    self.stack[-1]["qualname"])
        for default in node.args.defaults + node.args.kw_defaults:
            if default is not None:
                self.visit(default)
        for stmt in node.body:
            self.visit(stmt)
        self._pop()

    def visit_ListComp(self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp) -> None:
        """Visit a comprehension without counting its target as a class binding."""
        self.comp_depth += 1
        self.generic_visit(node)
        self.comp_depth -= 1

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Record attribute reads and assignments that can be attributed to a class."""
        self_name, owner = self._self()
        if isinstance(node.ctx, ast.Load):
            self.global_reads.add(node.attr)
            if owner is not None:
                self._record_attr_load(owner, self_name, node)
        elif (isinstance(node.ctx, (ast.Store, ast.Del))
              and owner is not None
              and self._is_self_name(node.value, self_name)):
            if isinstance(node.ctx, ast.Store):
                class_level = bool(self._scope().get("is_classmethod"))
                self._record_write(owner, node.attr, node, class_level,
                                   classmethod_write=class_level)
            else:  # del self.x counts as a read of the name
                self._record_read(owner, node.attr)
        self.generic_visit(node)

    def _record_attr_load(self, owner: str, self_name: str | None, node: ast.Attribute) -> None:
        """Recognize receiver, super, and class attribute reads."""
        base = node.value
        if self._is_self_name(base, self_name):
            if node.attr == "__dict__":
                self._class_info(owner).bulk_introspected = True
            else:
                self._record_read(owner, node.attr)
        elif (isinstance(base, ast.Call)
              and isinstance(base.func, ast.Name)
              and base.func.id in ("super", "type")):
            # super().x / type(self).x
            self._record_read(owner, node.attr)
        elif (isinstance(base, ast.Attribute)
              and base.attr == "__class__"
              and self._is_self_name(base.value, self_name)):
            self._record_read(owner, node.attr)

    def visit_Name(self, node: ast.Name) -> None:
        # class-body assignment:  class C: x = 1   ->  class attribute
        """Record names read or bound directly in a class body."""
        if (self._scope()["kind"] == "class" and self.comp_depth == 0):
            qualname = self._scope()["qualname"]
            if isinstance(node.ctx, ast.Store):
                if not (node.id.startswith("__") and node.id.endswith("__")):
                    self._record_write(qualname, node.id, node,
                                       class_level=True)
            elif isinstance(node.ctx, (ast.Load, ast.Del)):
                self._record_read(qualname, node.id)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        # "self.x += 1" both reads and writes x
        """Count augmented assignment as a read as well as a write."""
        self_name, owner = self._self()
        if (owner is not None and isinstance(node.target, ast.Attribute)
                and self._is_self_name(node.target.value, self_name)):
            self._record_read(owner, node.target.attr)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        # class-body "x: int" -- a real write for dataclasses/annotated
        # assignments with a value, a bare annotation otherwise
        """Distinguish annotated bindings and dataclass fields from bare annotations."""
        if (self._scope()["kind"] == "class"
                and self.comp_depth == 0
                and isinstance(node.target, ast.Name)):
            info = self._class_info(self._scope()["qualname"])
            if node.value is not None or info.is_dataclass:
                self._record_write(info.qualname,
                                   node.target.id, node, class_level=True)
        if node.value is None:
            # bare "self.x: int" assigns nothing -- not a write
            self.visit(node.annotation)
            return
        self.generic_visit(node)

    def _record_builtin_access(self, owner: str, function: str, node: ast.Call) -> None:
        """Record literal attribute names passed to supported builtins."""
        if len(node.args) < 2:
            return
        name = self._const_str(node.args[1])
        if name is None:
            return
        if function in ("getattr", "hasattr"):
            self._class_info(owner).statically_read.add(name)
        elif function == "setattr" and len(node.args) >= 3:
            class_level = bool(self._scope().get("is_classmethod"))
            self._record_write(owner, name, node, class_level,
                               classmethod_write=class_level, literal=True)

    def visit_Call(self, node: ast.Call) -> None:
        """Recognize explicit attribute builtins and bulk object inspection."""
        self_name, owner = self._self()
        if owner is not None and node.args and self._is_self_name(node.args[0], self_name):
            func = node.func
            function: str | None
            builtin: str | None
            if isinstance(func, ast.Name):
                function = builtin = func.id
            elif isinstance(func, ast.Attribute):
                function = func.attr
                builtin = function if isinstance(func.value, ast.Name) and func.value.id == "builtins" else None
            else:
                function = builtin = None
            if builtin in ("getattr", "hasattr", "setattr"):
                self._record_builtin_access(owner, builtin, node)
            elif function in _BULK_INTROSPECTION or function in ("copy", "deepcopy", "dumps"):
                self._class_info(owner).bulk_introspected = True
        self.generic_visit(node)


def _module_name(path: str, root: str) -> str:
    """Derive the module name used for exclusions and candidate matching."""
    rel = os.path.relpath(path, root)
    parts = rel.split(os.sep)
    if parts[-1] == "__init__.py":
        parts = parts[:-1]
    elif parts[-1].endswith(".py"):
        parts[-1] = parts[-1][:-3]
    return ".".join(part for part in parts if part and part != ".")


_PYTHON_SHEBANG = re.compile(
    rb"^#![ \t]*(?:[^ \t\r\n]*/)?"
    rb"(?:env(?:[ \t]+-S)?[ \t]+)?"
    rb"(?:pythonw?|pypy)(?:[0-9]+(?:\.[0-9]+)*)?(?=[ \t\r\n]|$)"
)


def _has_python_shebang(path: str) -> bool:
    """Recognize Python interpreters in an extensionless file's first line."""
    try:
        with open(path, "rb") as stream:
            return bool(_PYTHON_SHEBANG.match(stream.readline(256)))
    except OSError:
        return False


def iter_python_files(root: str) -> Iterator[str]:
    """Yield Python sources in the requested file or directory tree."""
    if os.path.isfile(root):
        yield os.path.abspath(root)
        return
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [directory for directory in dirnames if directory not in _SKIP_DIRS
                       and not directory.startswith(".")]
        for name in filenames:
            path = os.path.join(dirpath, name)
            if name.endswith(".py") or (not os.path.splitext(name)[1]
                                        and os.path.isfile(path)
                                        and _has_python_shebang(path)):
                yield path


def _restore(rows: list[CacheRow], module: str, path: str) -> dict[str, ClassInfo]:
    """Rebuild class metadata from the JSON cache representation."""
    classes = {}
    for name, line, writes, reads, methods, bulk, dataclass_type, class_writes in rows:
        sites = {key: AttrSite(path, lineno, display, level, classmethod_write)
                 for key, lineno, display, level, classmethod_write in writes}
        classes[name] = ClassInfo(module=module, qualname=name, file=path, line=line,
                                  written=sites, statically_read=set(reads),
                                  method_qualnames=set(methods), bulk_introspected=bulk,
                                  is_dataclass=dataclass_type,
                                  class_writes={k: [tuple(v) for v in entries]
                                                for k, entries in class_writes.items()})
    return classes


def _save(cache_file: Path, digest: str, classes: dict[str, ClassInfo], reads: set[str], suppressed: set[int], attributes: set[tuple[int, str]]) -> None:
    """Atomically store the reusable static facts for one source file."""
    rows = []
    for info in classes.values():
        writes = [[key, site.line, site.display, site.class_level, site.classmethod_write]
                  for key, site in info.written.items()]
        rows.append([info.qualname, info.line, writes, sorted(info.statically_read),
                     sorted(info.method_qualnames), info.bulk_introspected,
                     info.is_dataclass, info.class_writes])
    # Workers may scan the same file concurrently. Publish only complete JSON.
    fd, name = tempfile.mkstemp(dir=cache_file.parent)
    temp_path = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump([digest, rows, sorted(reads), sorted(suppressed), sorted(attributes)], stream)
        temp_path.replace(cache_file)
    finally:
        temp_path.unlink(missing_ok=True)


def _suppresses_warning(comment: str) -> bool:
    """Recognize an inline blanket suppression or a supported diagnostic code."""
    match = re.match(r"#\s*noqa\b(.*)", comment, re.IGNORECASE)
    if match is None:
        return False
    suffix = match[1].lstrip()
    if not suffix.startswith(":"):
        return True
    codes = suffix[1:].split("#", 1)[0]
    return not {"V101", "DC05"}.isdisjoint(re.split(r"[,\s]+", codes.upper()))


def _scan_source(source: bytes, path: str, module: str, reads_only: bool) -> FileFacts:
    """Parse source bytes and collect facts required by the scan mode."""
    tree = ast.parse(source.decode("utf-8"), filename=path)
    suppressed = set()
    attributes = set()
    if reads_only:
        classes = {}
        reads = {node.attr for node in ast.walk(tree)
                 if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)}
    else:
        visitor = _Visitor(module, path)
        visitor.visit(tree)
        classes, reads = visitor.classes, visitor.global_reads
        if b"noqa" in source.lower():
            suppressed = {
                token.start[0] for token in tokenize.tokenize(BytesIO(source).readline)
                if token.type == tokenize.COMMENT
                and _suppresses_warning(token.string)
            }
        attributes = {
            (info.written[name].line, info.written[name].display)
            for info in classes.values() for name, lines in info.write_lines.items()
            if not suppressed.isdisjoint(lines)
        }
    return classes, reads, suppressed, attributes


def _file_facts(path: str, module: str, cache_dir: Path | None, reads_only: bool=False) -> FileFacts:
    """Reuse cached facts when the filename, scan mode, and content match."""
    source = Path(path).read_bytes()
    if cache_dir is not None:
        key = hashlib.sha256(os.fsencode(path) + bytes([reads_only])).hexdigest()
        cache_file = cache_dir / key
        digest = hashlib.sha256(source).hexdigest()
        try:
            saved_digest, rows, reads, suppressed, attributes = json.loads(cache_file.read_bytes())
            if saved_digest == digest:
                return _restore(rows, module, path), set(reads), set(suppressed), {tuple(site) for site in attributes}
        except (OSError, ValueError, TypeError, KeyError):
            pass

    classes, reads, suppressed, attributes = _scan_source(source, path, module, reads_only)
    if cache_dir is not None:
        try:
            _save(cache_file, digest, classes, reads, suppressed, attributes)
        except OSError:
            pass  # An unwritable cache must not change the analysis.
    return classes, reads, suppressed, attributes


def prepare_cache(directory: Path) -> Path:
    # Rule changes and Python AST changes invalidate all cached file facts.
    """Create a cache directory keyed by Python and analyzer implementation."""
    version = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
    directory = directory / f"{sys.implementation.cache_tag}-{version}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def analyze_file(path: str, module: str, analysis: Analysis, cache_dir: Path | None=None) -> None:
    """Merge one source file's findings and suppressions into the tree analysis."""
    classes, reads, suppressed, attributes = _file_facts(path, module, cache_dir)
    analysis.suppressed_sites.update((path, line) for line in suppressed)
    analysis.suppressed_attributes.update((path, line, name) for line, name in attributes)
    analysis.classes.setdefault(module, {}).update(classes)
    analysis.global_attr_reads.update(reads)


def analyze(root: str, skip: frozenset[str] = frozenset(), *,
            exclude_modules: tuple[str, ...] = (), cache_dir: Path | None = None) -> Analysis:
    """Analyze every .py file under *root*; returns class-level findings."""
    root = os.path.abspath(root)
    # never instrument the tool's own modules
    own_pkg = os.path.dirname(os.path.abspath(__file__)) + os.sep
    analysis = Analysis(root=root)
    patterns = tuple(re.compile(pattern) for pattern in exclude_modules)
    for path in iter_python_files(root):
        if path in skip or path.startswith(own_pkg):
            continue
        module = _module_name(path, root)
        if any(pattern.search(module) for pattern in patterns):
            analysis.excluded_files.add(path)
            continue
        try:
            analyze_file(path, module, analysis, cache_dir)
        except (SyntaxError, OSError, UnicodeDecodeError):
            continue
    # C.x bypasses instance wrappers. Preserve evidence from excluded callers.
    if any(site.class_level for classes in analysis.classes.values()
           for info in classes.values() for site in info.written.values()):
        for path in analysis.excluded_files:
            try:
                _, reads, _, _ = _file_facts(path, "", cache_dir, reads_only=True)
                analysis.global_attr_reads.update(reads)
            except (SyntaxError, OSError, UnicodeDecodeError):
                continue
    for module_classes in analysis.classes.values():
        for info in module_classes.values():
            for mangled, site in info.written.items():
                if site.class_level and mangled in analysis.global_attr_reads:
                    # C.x style reads can't be tracked at runtime -> be lenient
                    info.statically_read.add(mangled)
    return analysis
