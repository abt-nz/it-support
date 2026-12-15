# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The configuration reference is no longer a file of the repository: tools/gen_configuration_md.py prints it. Tests that check what it
says read it from the generator."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def load_generator():
    spec = importlib.util.spec_from_file_location("gen_configuration_md", ROOT / "tools" / "gen_configuration_md.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def configuration_page() -> str:
    return load_generator().render()
