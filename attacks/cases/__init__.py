"""Every module here whose name starts with "c" defines one CASE."""
from __future__ import annotations

import importlib
import pkgutil

from attacks.model import Case


def load_cases() -> list[Case]:
    names = sorted(module.name for module in pkgutil.iter_modules(__path__) if module.name.startswith("c"))
    return sorted((importlib.import_module(f"{__name__}.{name}").CASE for name in names), key=lambda case: case.number)
