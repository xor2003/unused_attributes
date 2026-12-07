"""Hot-path wrappers installed on candidate classes.

Kept in a separate module so it can optionally be compiled with Cython
(pure-Python mode) -- setup.py cythonizes this file when Cython is
available at build time.  It must stay free of dynamic tricks so the
compiled version behaves identically.
"""
import sys


def _unwrap(fn):
    """Return the real original behind our own wrappers (stacked patching)."""
    seen = set()
    while getattr(fn, "__ua_orig__", None) is not None and id(fn) not in seen:
        seen.add(id(fn))
        fn = fn.__ua_orig__
    return fn


READ = 1
WRITTEN = 2
INDIRECT = 4
INDIRECT_NAMES = frozenset({"__dict__", "__reduce__", "__reduce_ex__", "__getstate__"})


def install(cls, counts, sites, owner, reads, writes, root=""):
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

    def __getattribute__(self, name, _unread=unread, _orig=orig_get):
        value = _orig(self, name)
        if name in _unread:
            reads.add(name)
            _unread.discard(name)
        return value

    def __setattr__(self, name, value,
                    _counts=counts, _sites=sites, _orig=orig_set,
                    _owner=owner, _me=__file__, _root=root):
        result = _orig(self, name, value)
        if name in writes:
            return result
        if name not in _counts:
            # compiled versions of this module leave no Python frame, so
            # walk to the first frame outside this file
            frame = sys._getframe(0)
            while frame.f_code.co_filename == _me:
                frame = frame.f_back
            fname = frame.f_code.co_filename
            if _root and not fname.startswith(_root):
                return result
            _counts[name] = 0
            _sites[name] = (fname, frame.f_lineno, name, _owner)
            unread.add(name)
        writes.add(name)
        return result

    __getattribute__.__ua_orig__ = orig_get
    __setattr__.__ua_orig__ = orig_set
    try:
        cls.__getattribute__ = __getattribute__
        cls.__setattr__ = __setattr__
    except (AttributeError, TypeError):
        return False
    return True
