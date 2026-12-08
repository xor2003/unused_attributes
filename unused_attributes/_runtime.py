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
import importlib.abc
import inspect
import os
import sys
import weakref
from dataclasses import (  # type: ignore[attr-defined]
    _FIELD_INITVAR,
    dataclass,
    field,
    fields,
)
from functools import wraps
from types import FunctionType, MemberDescriptorType, MethodType

from . import _hot
from ._static import Analysis, ClassInfo

_CLASS_BOUND = 8
_CLASSMETHOD_WRITE = 16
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
    counts: dict
    sites: dict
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
    evidence: dict[tuple[str, int, str], tuple[str, int]] = field(default_factory=dict)

    notes: list[str] = field(default_factory=list)

    def observe(self, site, flags):
        filename, line, name, owner = site
        key = (filename, line, _norm_display(name))
        previous_owner, previous_flags = self.evidence.get(key, (owner, 0))
        self.evidence[key] = (previous_owner, previous_flags | flags)

    def render(self):
        self.lines.clear()
        self.notes = []
        for (filename, line, name), (owner, flags) in sorted(self.evidence.items()):
            label = f"in class {owner} attribute '{name}'"
            if flags & _hot.READ:
                continue
            if not flags & _hot.WRITTEN:
                self.notes.append(f"{filename}:{line}: {label}: write unobserved")
            elif flags & _hot.INDIRECT:
                self.notes.append(f"{filename}:{line}: {label}: possible indirect read")
            else:
                self.lines.append(f"{filename}:{line}: V101: {label} was never read")


def _track_frozen_init(cls, counts, writes):
    params = getattr(cls, "__dataclass_params__", None)
    if params is None or not params.frozen:
        return
    stored_fields = {item.name for item in fields(cls)} & counts.keys()
    # Use the dataclass classification for postponed annotations as well.
    for name, item in cls.__dataclass_fields__.items():
        if name in counts and item._field_type is _FIELD_INITVAR:
            counts[name] &= ~(_CLASS_BOUND | _CLASSMETHOD_WRITE)
    if not stored_fields:
        return
    slots = {
        name: descriptor for name in stored_fields
        if isinstance(descriptor := inspect.getattr_static(cls, name, None),
                      MemberDescriptorType)
    }
    # Frozen initializers bypass the setattr wrapper via object.__setattr__.
    # Class defaults and unpopulated slots alone are not instance writes.
    for name in stored_fields:
        counts[name] &= ~(_CLASS_BOUND | _CLASSMETHOD_WRITE)
    original = cls.__init__

    @wraps(original)
    def __init__(self, *args, **kwargs):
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

    cls.__init__ = __init__


class _CandidateFinder(importlib.abc.MetaPathFinder):
    """Import hook: patch candidate classes right after their module loads."""

    def __init__(self, tracker):
        self.tracker = tracker

    def find_spec(self, fullname, path=None, target=None):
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

        def exec_module(module, _orig=orig_exec, _name=fullname):
            _orig(module)
            self.tracker.patch_module(_name, module)

        try:
            spec.loader.exec_module = exec_module
        except (AttributeError, TypeError):
            pass
        return spec


class Tracker:
    def __init__(self, analysis: Analysis, script_module: str = "__main__",
                 verbose: bool = False):
        self._excluded_files = analysis.excluded_files
        self._suppressed_sites = analysis.suppressed_sites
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
        # A record identifies each instrumented class. None marks an attempted patch.
        self._state: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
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
    def _key(klass) -> tuple[str, str]:
        return (getattr(klass, "__module__", "") or "",
                getattr(klass, "__qualname__", "") or "")

    def _info_for(self, cls, *, pending_only=True):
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

    def _mro_has_pending(self, cls) -> bool:
        try:
            mro = cls.__mro__
        except AttributeError:
            return False
        for base in mro[1:]:
            key, _ = self._info_for(base)
            if key is not None:
                return True
        return False

    def _resolve(self, key):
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

    def _seed(self, cls):
        """counts/sites dicts for cls, merged from pending MRO classes."""
        counts: dict = {}
        sites: dict = {}
        for base in reversed(getattr(cls, "__mro__", (cls,))):
            _, bi = self._info_for(base, pending_only=False)
            if bi is not None:
                for name, site in bi.written.items():
                    counts[name] = _hot.READ if name in bi.statically_read else 0
                    if bi.bulk_introspected:
                        counts[name] |= _hot.INDIRECT
                    if site.classmethod_write:
                        counts[name] |= _CLASSMETHOD_WRITE
                    if site.class_level and name in vars(base):
                        counts[name] |= _CLASS_BOUND
                    sites[name] = (site.file, site.line, site.display,
                                   bi.qualname)
        return counts, sites

    def _pop_key(self, matched_key):
        self.pending.pop(matched_key, None)
        twin = self._twin.get(matched_key)
        if twin is not None:
            self.pending.pop(twin, None)
        if not self.pending and not self._has_local_classes:
            self._disable()

    def _patch(self, cls, instantiated: bool):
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

    def _consider(self, cls, constructing=False):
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

    def patch_module(self, module_name: str, module):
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
        if not self.pending and not self._has_local_classes:
            self._disable()

    # ---- monitoring ------------------------------------------------------

    def _on_call(self, code, offset, callable_, arg0):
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

    def _consider_method_owner(self, owner_key, module, arg0):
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

    def start(self, register_exit: bool = True):
        if self._started:
            return
        self._started = True
        # patch candidates whose modules are already imported
        for module_name in list(self._by_module):
            module = sys.modules.get(module_name)
            if module is not None:
                self.patch_module(module_name, module)
        sys.meta_path.insert(0, self._finder)
        if self.pending:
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
                sys.monitoring.set_events(self._tool_id, _EVENTS.CALL)
        if register_exit:
            atexit.register(self.report)

    def _disable(self):
        if self._tool_id is not None:
            try:
                sys.monitoring.set_events(self._tool_id, 0)
                sys.monitoring.register_callback(
                    self._tool_id, _EVENTS.CALL, None)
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
            cname = f"{rec.cls.__module__}.{rec.cls.__qualname__}"
            active = rec.instantiated or bool(rec.writes)
            indirect = not rec.reads.isdisjoint(_hot.INDIRECT_NAMES)
            if active:
                report.exercised.append(cname)
            else:
                report.uninstantiated.append(cname)
            namespace = vars(rec.cls)
            for name, flags in rec.counts.items():
                if name in rec.reads:
                    flags |= _hot.READ
                if indirect:
                    flags |= _hot.INDIRECT
                class_bound = flags & _CLASS_BOUND or (flags & _CLASSMETHOD_WRITE and name in namespace)
                if name in rec.writes or (active and class_bound):
                    flags |= _hot.WRITTEN
                site = rec.sites[name]
                if site[0] not in self._excluded_files and site[:2] not in self._suppressed_sites:
                    report.observe(site, flags)
        report.unexercised = sorted({f"{m}.{q}" for m, q in self.pending})
        report.render()
        self._result = report
        return self._result

    def report(self):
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
