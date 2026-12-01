"""Simulate a headless dependency set inside the provisioned interpreter."""
import sys
from importlib.abc import MetaPathFinder


class NoQt(MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"PySide6", "shiboken6"}:
            raise ModuleNotFoundError(fullname, name=fullname)


sys.meta_path.insert(0, NoQt())
