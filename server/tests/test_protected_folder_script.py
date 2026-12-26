# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Static checks of protected_folder/prepare.ps1, the script that prepares the protected upload folder. It runs in the CI job `windows`
(daemon/core/ops/protected_folder_windows_test.go); here only what the text itself shows."""
import re
from importlib import resources
from pathlib import Path

from it_support import protected_folder as pf
from it_support import uia
from test_uia import PS51_DEFAULT_ALIASES


def source() -> str:
    return resources.files("it_support").joinpath("protected_folder/prepare.ps1").read_text(encoding="utf-8")


def code_lines() -> list[str]:
    return [ln for ln in (raw.strip() for raw in source().splitlines()) if ln and not ln.startswith("#")]


def test_the_package_data_holds_the_script():
    project = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"protected_folder/*.ps1"' in project
    assert "@@PF1@@" in source() and "@@PF2@@" in source()


def test_script_is_ascii():
    assert source().isascii()


def test_script_functions_are_not_shadowed_by_powershell_aliases():
    src = "\n".join(code_lines())
    names = re.findall(r"(?im)^\s*function\s+([\w-]+)", src) + re.findall(r"(?i)[;{]\s*function\s+([\w-]+)", src)
    assert sorted(names) == ["Shut", "Stat"]
    shadowed = sorted({n for n in names if n.lower() in PS51_DEFAULT_ALIASES})
    assert not shadowed, f"prepare.ps1 functions named like a PowerShell alias (the alias wins): {shadowed}"


def test_script_uses_nothing_that_constrained_language_mode_or_the_path_could_change():
    code = "\n".join(code_lines()).lower()
    for forbidden in ("::", "add-type", "new-object", "invoke-expression", "$env:path"):
        assert forbidden not in code, forbidden


def test_every_literal_ends_on_its_line():
    # minify works line by line: a here-string or a literal over a line end would be changed
    for ln in code_lines():
        rest = uia._PS_LITERAL.sub("", ln)
        assert not re.search(r"""@['"]""", rest), ln  # a here-string; the result lines end in @" inside a literal
        assert "'" not in rest and '"' not in rest, ln


def test_the_script_takes_the_same_program_files_paths_as_the_relay():
    assert f"-cnotmatch '^{pf.PROGRAMS_RE.pattern.replace('(?:', '(')}$'" in source()


def test_minified_script_stays_small():
    assert len(pf.script()) < 3000
