"""Runtime verification for unused_attributes.

Only *candidate* classes (those that, per the AST pass, write at least one
attribute) are instrumented.  Instrumentation is triggered lazily by
``sys.monitoring`` CALL events -- patching a class when it is instantiated
or when one of its methods is first called -- and eagerly by a meta-path
import hook for module-level classes.  Monitoring disables itself once
every pending candidate has been seen unless local classes can be recreated.
Attribute wrappers continue to collect evidence on instrumented classes.
"""
from __future__ import annotations

import atexit
import dis
import importlib.abc
import inspect
import os
import sys
import weakref
from collections.abc import Callable, Sequence
from dataclasses import (
    _FIELD_INITVAR,  # ty: ignore[missing-module-member]
    dataclass,
    field,
    fields,
    is_dataclass,
)
from functools import wraps
from importlib.machinery import ModuleSpec
from itertools import pairwise
from types import (
    CodeType,
    FrameType,
    FunctionType,
    MemberDescriptorType,
    MethodType,
    ModuleType,
)

from . import _hot
from ._static import Analysis, ClassInfo, ClassWrite

Site = tuple[str, int, str, str]
ClassKey = tuple[str, str]
InstructionSite = tuple[int, str, bool]

_CLASS_BOUND = 8
_CLASSMETHOD_SITE = 16
_EVENTS = sys.monitoring.events
_MISSING = sys.monitoring.MISSING


def _norm_display(name: str) -> str:
    """'_Cls__attr' (mangled runtime name) -> '__attr' (source form)."""
    if name.startswith("_") and not name.startswith("__") \
            and "__" in name[1:]:
        return "__" + name.split("__", 1)[1]
    return name


@dataclass
class _Record:
    cls: type
    counts: dict[str, int]
    sites: dict[str, Site]
    reads: set[str]
    writes: set[str]
    instantiated: bool = False


@dataclass
class Report:
    """Aggregated findings; produced once by Tracker.finish()."""
    lines: list[str] = field(default_factory=list)        # "file:line: V101: ..." strings, sorted
    uninstantiated: list[str] = field(default_factory=list)  # instrumented classes with no usage
    unexercised: list[str] = field(default_factory=list)  # pending classes never seen at all
    exercised: list[str] = field(default_factory=list)
    evidence: dict[tuple[str, int, str, str], tuple[str, int]] = field(default_factory=dict)

    notes: list[str] = field(default_factory=list)

    def observe(self, site: Site, flags: int, target: str="") -> None:
        filename, line, name, owner = site
        key = (filename, line, _norm_display(name), target)
        previous_owner, previous_flags = self.evidence.get(key, (owner, 0))
        self.evidence[key] = (previous_owner, previous_flags | flags)

    def render(self) -> None:
        self.lines.clear()
        self.notes = []
        for (filename, line, name, _), (owner, flags) in sorted(self.evidence.items()):
            label = f"in class {owner} attribute '{name}'"
            if flags & _hot.READ:
                continue
            if not flags & _hot.WRITTEN:
                self.notes.append(f"{filename}:{line}: {label}: write unobserved")
            elif flags & _hot.INDIRECT:
                self.notes.append(f"{filename}:{line}: {label}: possible indirect read")
            else:
                self.lines.append(f"{filename}:{line}: V101: {label} was never read")


def _track_frozen_init(cls: type, counts: dict[str, int], writes: set[str]) -> None:
    params = getattr(cls, "__dataclass_params__", None)
    if params is None or not is_dataclass(cls):
        return
    stored_fields = {item.name for item in fields(cls)} & counts.keys()
    # Use the dataclass classification for postponed annotations as well.
    for name, item in cls.__dataclass_fields__.items():
        if name in counts and getattr(item, "_field_type", None) is _FIELD_INITVAR:
            counts[name] = _hot.READ
    if not params.frozen or not stored_fields:
        return
    slots = {
        name: descriptor for name in stored_fields
        if isinstance(descriptor := inspect.getattr_static(cls, name, None),
                      MemberDescriptorType)
    }
    # Frozen initializers bypass the setattr wrapper via object.__setattr__.
    # Class defaults and unpopulated slots alone are not instance writes.
    for name in stored_fields:
        counts[name] &= ~_CLASS_BOUND
    original = cls.__init__

    @wraps(original)
    def __init__(self: object, *args: object, **kwargs: object) -> None:
        original(self, *args, **kwargs)
        try:
            namespace = object.__getattribute__(self, "__dict__")
        except AttributeError:
            namespace = {}
        writes.update(stored_fields.intersection(namespace))
        for name, descriptor in slots.items():
            try:
                descriptor.__get__(self, type(self))
            except AttributeError:
                continue
            writes.add(name)

    cls.__init__ = __init__  # ty: ignore[invalid-assignment]


class _CandidateFinder(importlib.abc.MetaPathFinder):
    """Import hook: patch candidate classes right after their module loads."""

    def __init__(self, tracker: Tracker) -> None:
        self.tracker = tracker

    def find_spec(self, fullname: str, path: Sequence[str] | None=None, target: ModuleType | None=None) -> ModuleSpec | None:
        if fullname not in self.tracker._by_module:
            return None
        spec = None
        for finder in sys.meta_path:
            if finder is self:
                continue
            try:
                spec = finder.find_spec(fullname, path, target)
            except Exception:  # noqa: BLE001 - third-party finders may raise anything; never break import
                try:
                    spec = finder.find_spec(fullname, path)
                except Exception:  # noqa: BLE001
                    spec = None
            if spec is not None:
                break
        if spec is None or spec.loader is None:
            return spec
        orig_exec = spec.loader.exec_module

        def exec_module(module: ModuleType, _orig: Callable[[ModuleType], None]=orig_exec, _name: str=fullname) -> None:
            _orig(module)
            self.tracker.patch_module(_name, module)

        try:
            spec.loader.exec_module = exec_module
        except (AttributeError, TypeError):
            pass
        return spec


class Tracker:
    def __init__(self, analysis: Analysis, script_module: str = "__main__",
                 verbose: bool = False) -> None:
        self._excluded_files = analysis.excluded_files
        self._suppressed_sites = analysis.suppressed_sites
        self._suppressed_attributes = analysis.suppressed_attributes
        self.verbose = verbose
        self._script_module = script_module
        # only dynamically-discovered write sites under the analyzed root are
        # meaningful; foreign frames (library base classes) are ignored
        self._root_prefix = os.path.join(analysis.root, "") \
            if analysis.root else ""
        self.pending: dict[tuple[str, str], ClassInfo] = analysis.candidates()
        # alias the script's classes under __main__ (runpy sets __module__)
        self._twin: dict[tuple[str, str], tuple[str, str]] = {}
        for (module, qualname), info in list(self.pending.items()):
            if module == script_module:
                alias = ("__main__", qualname)
                self.pending[alias] = info
                self._twin[alias] = (module, qualname)
                self._twin[(module, qualname)] = alias
        # (abs file path, qualname) -> pending key; robust against unusual
        # import names (pytest modules, importlib file loads, __main__).
        # Note a bare-qualname fallback would mis-patch same-named classes
        # in unrelated packages -- file matching is the safe fallback.
        self._by_file: dict[tuple[str, str], tuple[str, str]] = {}
        for key, info in self.pending.items():
            self._by_file[(os.path.abspath(info.file), key[1])] = key
        self._by_module: dict[str, list[tuple[str, str]]] = {}
        for key in self.pending:
            if key[0] != "__main__":
                self._by_module.setdefault(key[0], []).append(key)
        self._definitions = dict(self.pending)
        self._has_local_classes = any("<locals>" in q.split(".") for _, q in self.pending)
        self._method_owners: dict[str, dict[str, tuple[str, str]]] = {}
        for key, info in self.pending.items():
            for mq in info.method_qualnames:
                self._method_owners.setdefault(mq, {})[os.path.abspath(info.file)] = key
        self._writers = {
            (info.file, method): (info, writes)
            for info in self._definitions.values()
            for method, writes in info.class_writes.items()
        }
        self._writer_names = {method for _, method in self._writers}
        self._writer_code: dict[int, tuple[CodeType, ClassInfo, dict[int, InstructionSite], set[int]]] = {}
        self._pending_writes: dict[FrameType, tuple[int, type, ClassInfo, str]] = {}
        self._class_writes: dict[tuple, tuple[ClassInfo, str]] = {}
        # A record identifies each instrumented class. None marks an attempted patch.
        self._state: weakref.WeakKeyDictionary[type, _Record | None] = weakref.WeakKeyDictionary()
        # Most calls involve the same few unrelated types. A bounded set avoids
        # constructing a weak reference for each such call without retaining
        # every short-lived type that an application creates.
        self._irrelevant: set[type] = set()
        self.records: list[_Record] = []
        self._finder = _CandidateFinder(self)
        self._tool_id: int | None = None
        self._started = False
        self._result: Report | None = None

    # ---- class matching -------------------------------------------------

    @staticmethod
    def _key(klass: type) -> tuple[str, str]:
        return (getattr(klass, "__module__", "") or "",
                getattr(klass, "__qualname__", "") or "")

    def _info_for(self, cls: type, *, pending_only: bool=True) -> tuple[ClassKey | None, ClassInfo | None]:
        """(matched pending key, ClassInfo) for cls, or (None, None)."""
        key = self._key(cls)
        definitions = self.pending if pending_only else self._definitions
        module = sys.modules.get(key[0])
        path = getattr(module, "__file__", None) if module else None
        if path:
            key = self._by_file.get((os.path.abspath(path), key[1]))
        if key is not None and (info := definitions.get(key)) is not None:
            return key, info
        return None, None

    def _mro_has_pending(self, cls: type) -> bool:
        try:
            mro = cls.__mro__
        except AttributeError:
            return False
        for base in mro[1:]:
            key, _ = self._info_for(base)
            if key is not None:
                return True
        return False

    def _resolve(self, key: ClassKey) -> type | None:
        """Locate a pending class object via sys.modules + qualname walk."""
        module = sys.modules.get(key[0])
        if module is None:
            return None
        obj = module
        for part in key[1].split("."):
            if part == "<locals>":
                return None
            obj = getattr(obj, part, None)
            if obj is None:
                return None
        return obj if isinstance(obj, type) else None

    # ---- patching --------------------------------------------------------

    def _seed(self, cls: type) -> tuple[dict[str, int], dict[str, Site]]:
        """counts/sites dicts for cls, merged from pending MRO classes."""
        counts: dict[str, int] = {}
        sites: dict[str, Site] = {}
        for base in reversed(getattr(cls, "__mro__", (cls,))):
            _, bi = self._info_for(base, pending_only=False)
            if bi is not None:
                for name, site in bi.written.items():
                    counts[name] = _hot.READ if name in bi.statically_read else 0
                    if bi.bulk_introspected:
                        counts[name] |= _hot.INDIRECT
                    if site.classmethod_write:
                        counts[name] |= _CLASSMETHOD_SITE
                    if site.class_level and not site.classmethod_write and name in vars(base):
                        counts[name] |= _CLASS_BOUND
                    sites[name] = (site.file, site.line, site.display,
                                   bi.qualname)
        return counts, sites

    def _pop_key(self, matched_key: ClassKey) -> None:
        self.pending.pop(matched_key, None)
        twin = self._twin.get(matched_key)
        if twin is not None:
            self.pending.pop(twin, None)
        if not self.pending and not self._has_local_classes and not self._writers:
            self._disable()

    def _patch(self, cls: type, instantiated: bool) -> _Record | None:
        matched_key, _ = self._info_for(cls)
        counts, sites = self._seed(cls)
        owner = getattr(cls, "__qualname__", getattr(cls, "__name__", "?"))
        reads: set[str] = set()
        writes: set[str] = set()
        if not _hot.install(cls, counts, sites, owner, reads, writes, self._root_prefix):
            # cannot instrument this class; do not keep waiting for it
            if matched_key is not None:
                self._pop_key(matched_key)
            return None
        _track_frozen_init(cls, counts, writes)
        rec = _Record(cls=cls, counts=counts, sites=sites, reads=reads, writes=writes,
                      instantiated=instantiated)
        self._state[cls] = rec
        self.records.append(rec)
        if matched_key is not None:
            self._pop_key(matched_key)
        return rec

    def _consider(self, cls: type, constructing: bool=False) -> None:
        if cls in self._irrelevant:
            return
        try:
            state = self._state[cls]
        except KeyError:
            pass
        else:
            if state is not None:
                state.instantiated = True
            return
        _, info = self._info_for(cls, pending_only=False)
        if info is None and not self._mro_has_pending(cls):
            if len(self._irrelevant) >= 512:
                self._irrelevant.clear()
            self._irrelevant.add(cls)
            return
        if not constructing and self._resolve(self._key(cls)) is not cls:
            # still being decorated (or function-local): leave undecided so
            # a later CALL event or patch_module() can instrument it
            return
        self._state[cls] = None
        self._patch(cls, instantiated=True)

    def patch_module(self, module_name: str, module: ModuleType) -> None:
        """Called after a candidate-bearing module finishes importing."""
        for key in self._by_module.get(module_name, []):
            if key not in self.pending:
                continue
            cls = self._resolve(key)
            if cls is None or cls in self._state:
                continue
            if self._info_for(cls)[0] is None and \
                    not self._mro_has_pending(cls):
                self._state[cls] = None
                continue
            self._patch(cls, instantiated=False)
        if not self.pending and not self._has_local_classes and not self._writers:
            self._disable()

    # ---- monitoring ------------------------------------------------------

    def _watch_writer(self, code: CodeType) -> None:
        if code.co_qualname not in self._writer_names or id(code) in self._writer_code:
            return
        writer = self._writers.get((os.path.abspath(code.co_filename), code.co_qualname))
        if writer is None or self._tool_id is None:
            return
        info, writes = writer
        offsets = self._write_offsets(code, writes)
        self._writer_code[id(code)] = (code, info, offsets, {site[0] for site in offsets.values()})
        if offsets:
            sys.monitoring.set_local_events(self._tool_id, code, _EVENTS.INSTRUCTION)

    @staticmethod
    def _write_offsets(code: CodeType, writes: list[ClassWrite]) -> dict[int, InstructionSite]:
        sites = {(line, col): (name, call) for line, col, name, call in writes}
        offsets = {}
        for instruction, following in pairwise(dis.get_instructions(code)):
            position = instruction.positions
            site = sites.get((position.lineno, position.col_offset)) if position else None
            if site is None:
                continue
            name, call = site
            if ((call and instruction.opname.startswith("CALL"))
                    or (not call and instruction.opname == "STORE_ATTR"
                        and instruction.argval == name)):
                offsets[instruction.offset] = (following.offset, name, call)
        return offsets

    def _arm_write(self, frame: FrameType, info: ClassInfo, site: InstructionSite, target: object) -> None:
        following, name, _ = site
        if isinstance(target, type):
            self._pending_writes[frame] = (following, target, info, name)

    def _on_instruction(self, code: CodeType, offset: int) -> object:
        _, info, offsets, successors = self._writer_code[id(code)]
        if offset not in offsets and offset not in successors:
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        pending = self._pending_writes.pop(frame, None)
        if pending is not None and pending[0] == offset:
            _, target, owner, name = pending
            self._class_writes[target, owner.file, owner.qualname, name] = (owner, name)
        site = offsets.get(offset)
        if site is not None and not site[2]:
            self._arm_write(frame, info, site, frame.f_locals.get(code.co_varnames[0]))

    def _on_writer_start(self, code: CodeType, offset: int) -> object:
        self._watch_writer(code)
        return sys.monitoring.DISABLE

    def _on_writer_exception(self, code: CodeType, offset: int, exception: BaseException) -> None:
        if id(code) in self._writer_code:
            self._pending_writes.pop(sys._getframe(1), None)

    def _on_call(self, code: CodeType, offset: int, callable_: object, arg0: object) -> None:
        if callable_ is setattr and id(code) in self._writer_code:
            _, info, offsets, _ = self._writer_code[id(code)]
            site = offsets.get(offset)
            if site is not None and site[2]:
                self._arm_write(sys._getframe(1), info, site, arg0)
        if isinstance(callable_, type):
            self._consider(callable_, constructing=True)  # class decoration has finished
            recv = None
        else:
            recv = getattr(callable_, "__self__", None)
        if recv is not None:
            # bound method: receiver is the instance or the class (classmethod)
            self._consider(recv if isinstance(recv, type) else type(recv))
        elif arg0 is not _MISSING:
            if isinstance(arg0, type):
                self._consider(arg0)                # classmethod-style
            else:
                self._consider(type(arg0))          # method / plain call
        if not self._method_owners:
            return
        func = callable_.__func__ if isinstance(callable_, MethodType) else callable_
        if not isinstance(func, FunctionType):
            return
        function_code = func.__code__
        owners = self._method_owners.get(function_code.co_qualname)
        owner_key = owners.get(os.path.abspath(function_code.co_filename)) if owners else None
        if owner_key is not None:
            self._consider_method_owner(owner_key, func.__module__, arg0)

    def _consider_method_owner(self, owner_key: ClassKey, module: str, arg0: object) -> None:
        """Resolve the class for static or unbound calls without a receiver."""
        owner = self._resolve((module, owner_key[1]))
        if owner is None or self._info_for(owner, pending_only=False)[1] is not self._definitions[owner_key]:
            return
        try:
            static_call = (arg0 is _MISSING
                           or isinstance(arg0, type)
                           or not isinstance(arg0, owner))
        except TypeError:
            static_call = False
        if static_call:
            self._consider(owner)

    def start(self, register_exit: bool = True) -> None:
        if self._started:
            return
        self._started = True
        # patch candidates whose modules are already imported
        for module_name in list(self._by_module):
            module = sys.modules.get(module_name)
            if module is not None:
                self.patch_module(module_name, module)
        sys.meta_path.insert(0, self._finder)
        if self.pending or self._writers:
            for tool_id in (5, 4, 3, 2, 1, 0):
                try:
                    sys.monitoring.use_tool_id(tool_id, "unused_attributes")
                except ValueError:
                    continue
                self._tool_id = tool_id
                break
            if self._tool_id is not None:
                sys.monitoring.register_callback(
                    self._tool_id, _EVENTS.CALL, self._on_call)
                events = _EVENTS.CALL
                if self._writers:
                    sys.monitoring.register_callback(
                        self._tool_id, _EVENTS.INSTRUCTION, self._on_instruction)
                    sys.monitoring.register_callback(
                        self._tool_id, _EVENTS.PY_START, self._on_writer_start)
                    events |= _EVENTS.PY_START
                    for event in (_EVENTS.RAISE, _EVENTS.RERAISE, _EVENTS.EXCEPTION_HANDLED, _EVENTS.PY_UNWIND):
                        sys.monitoring.register_callback(self._tool_id, event, self._on_writer_exception)
                        events |= event
                sys.monitoring.set_events(self._tool_id, events)
        if register_exit:
            atexit.register(self.report)

    def _disable(self) -> None:
        if self._tool_id is not None:
            try:
                sys.monitoring.set_events(self._tool_id, 0)
                sys.monitoring.register_callback(
                    self._tool_id, _EVENTS.CALL, None)
                for code, _, _, _ in self._writer_code.values():
                    sys.monitoring.set_local_events(self._tool_id, code, 0)
                for event in (_EVENTS.INSTRUCTION, _EVENTS.PY_START, _EVENTS.RAISE, _EVENTS.RERAISE,
                              _EVENTS.EXCEPTION_HANDLED, _EVENTS.PY_UNWIND):
                    sys.monitoring.register_callback(self._tool_id, event, None)
                self._pending_writes.clear()
                sys.monitoring.free_tool_id(self._tool_id)
            except Exception:  # noqa: BLE001, S110 - teardown must never crash interpreter exit
                pass
            self._tool_id = None
        try:
            sys.meta_path.remove(self._finder)
        except ValueError:
            pass

    # ---- report ----------------------------------------------------------

    def finish(self) -> Report:
        """Stop tracking and aggregate findings.  Idempotent."""
        self._disable()
        if self._result is not None:
            return self._result
        # An attribute defined at a given site is "used" if it was read on
        # ANY patched class (e.g. a base-class attribute read through a
        # subclass instance).  Sites converge because the runtime write site
        # inside A.__init__ matches the AST definition site regardless of the
        # actual instance class.  Combine access flags per (file, line, name).
        report = Report()
        for rec in self.records:
            self._report_record(report, rec)
        self._report_class_writes(report)
        report.unexercised = sorted({f"{m}.{q}" for m, q in self.pending})
        report.render()
        self._result = report
        return self._result

    def _report_record(self, report: Report, rec: _Record) -> None:
        cname = f"{rec.cls.__module__}.{rec.cls.__qualname__}"
        active = rec.instantiated or bool(rec.writes)
        (report.exercised if active else report.uninstantiated).append(cname)
        indirect = not rec.reads.isdisjoint(_hot.INDIRECT_NAMES)
        for name, flags in rec.counts.items():
            site = rec.sites[name]
            if (site[0] in self._excluded_files or site[:2] in self._suppressed_sites
                    or site[:3] in self._suppressed_attributes):
                continue
            if name in rec.reads:
                flags |= _hot.READ
            if indirect:
                flags |= _hot.INDIRECT
            if name in rec.writes or (active and flags & _CLASS_BOUND):
                flags |= _hot.WRITTEN
            if flags & _CLASSMETHOD_SITE:
                report.observe((*site[:3], rec.cls.__qualname__), flags, cname)
            else:
                report.observe(site, flags)

    def _report_class_writes(self, report: Report) -> None:
        for (target, _, _, _), (info, name) in self._class_writes.items():
            site = info.written[name]
            if (site.file, site.line, site.display) in self._suppressed_attributes:
                continue
            flags = _hot.WRITTEN
            if name in info.statically_read:
                flags |= _hot.READ
            record = self._state.get(target)
            if record is not None and name in record.reads:
                flags |= _hot.READ
            target_name = f"{target.__module__}.{target.__qualname__}"
            report.observe((site.file, site.line, site.display, target.__qualname__), flags,
                           target_name)

    def report(self) -> None:
        result = self.finish()
        for line in result.lines:
            print(line, flush=True)
        if self.verbose:
            for note in result.notes:
                print(note, file=sys.stderr)
        if result.uninstantiated and self.verbose:
            print(f"note: {len(result.uninstantiated)} instrumented "
                  f"class(es) were never instantiated: "
                  f"{', '.join(result.uninstantiated)}", file=sys.stderr)
        if result.unexercised:
            print(f"note: {len(result.unexercised)} candidate class(es) were "
                  f"never exercised; their attributes were not checked",
                  file=sys.stderr)
            if self.verbose:
                for name in result.unexercised:
                    print(f"  {name}", file=sys.stderr)
