"""Hot-path wrappers installed on candidate classes.

Kept in a separate module so it can optionally be compiled with Cython
(pure-Python mode) -- setup.py cythonizes this file when Cython is
available at build time.  It must stay free of dynamic tricks so the
compiled version behaves identically.
"""
from __future__ import annotations

import sys
from collections.abc import Callable


def _unwrap(fn: Callable[..., object]) -> Callable[..., object]:
    """Return the real original behind our own wrappers (stacked patching)."""
    seen = set()
    while (original := getattr(fn, "__ua_orig__", None)) is not None and id(fn) not in seen:
        seen.add(id(fn))
        fn = original
    return fn


READ = 1
WRITTEN = 2
INDIRECT = 4
INDIRECT_NAMES = frozenset({"__dict__", "__reduce__", "__reduce_ex__", "__getstate__"})


def install(cls: type, counts: dict[str, int], sites: dict[str, tuple[str, int, str, str]], owner: str, reads: set[str], writes: set[str], root: str="") -> bool:
    """Patch cls.__getattribute__ / cls.__setattr__ to track attribute use.

    counts: dict attr_name -> access flags (pre-seeded by the caller)
    sites:  dict attr_name -> (file, line, display_name, owner_qualname)
    owner:  qualname used for attributes first seen written on cls
    root:   path prefix; dynamically-discovered write sites outside it are
            ignored (base-class internals from libraries are not findings)
    Returns True on success.
    """
    try:
        orig_get = _unwrap(cls.__getattribute__)
        orig_set = _unwrap(cls.__setattr__)
    except AttributeError:
        return False

    unread = {name for name, flags in counts.items() if not flags & READ}
    unread.update(INDIRECT_NAMES)

    def __getattribute__(self: object, name: str, _unread: set[str]=unread, _orig: Callable[..., object]=orig_get) -> object:
        """Delegate attribute access and record the first relevant successful read."""
        value = _orig(self, name)
        if name in _unread:
            reads.add(name)
            _unread.discard(name)
        return value

    def __setattr__(self: object, name: str, value: object,
                    _counts: dict[str, int]=counts, _sites: dict[str, tuple[str, int, str, str]]=sites, _orig: Callable[..., object]=orig_set,
                    _owner: str=owner, _me: str=__file__, _root: str=root) -> object:
        """Delegate assignment and record the first successful write and its source."""
        result = _orig(self, name, value)
        if name in writes:
            return result
        if name not in _counts:
            # compiled versions of this module leave no Python frame, so
            # walk to the first frame outside this file
            frame = sys._getframe(0)
            while frame is not None and frame.f_code.co_filename == _me:
                frame = frame.f_back
            if frame is None:
                return result
            fname = frame.f_code.co_filename
            if _root and not fname.startswith(_root):
                return result
            _counts[name] = 0
            _sites[name] = (fname, frame.f_lineno, name, _owner)
            unread.add(name)
        writes.add(name)
        return result

    __getattribute__.__ua_orig__ = orig_get  # ty: ignore[missing-attribute]
    __setattr__.__ua_orig__ = orig_set  # ty: ignore[missing-attribute]
    try:
        cls.__getattribute__ = __getattribute__  # ty: ignore[invalid-assignment]
        cls.__setattr__ = __setattr__  # ty: ignore[invalid-assignment]
    except (AttributeError, TypeError):
        return False
    return True
