"""Optional Cython build for the hot-path module.

_installing_ unused_attributes never requires Cython: the package works
pure-Python.  When Cython is available at build time, unused_attributes/_hot.py
is compiled to an extension module (same file name -> automatically picked
over the .py at import time), speeding up the per-attribute-access wrappers.
"""
from pathlib import Path

from setuptools import setup
from setuptools.command.egg_info import egg_info


class BuildEggInfo(egg_info):
    """Keep distribution metadata outside the source import path."""
    def finalize_options(self) -> None:
        # Keep build metadata off the source checkout's import path. Respect
        # the output directory supplied by PEP 517 metadata and sdist builds.
        """Select a build directory when the caller leaves the metadata path unset."""
        if self.egg_base is None:
            self.egg_base = "build"
            Path(self.egg_base).mkdir(exist_ok=True)
        super().finalize_options()


ext_modules = []
try:
    from Cython.Build import cythonize
except ImportError:
    pass
else:
    ext_modules = cythonize(
        ["unused_attributes/_hot.py"],
        compiler_directives={"language_level": "3", "annotation_typing": False},
    )

setup(ext_modules=ext_modules, cmdclass={"egg_info": BuildEggInfo})
