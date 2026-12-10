# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import ast
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from support.py38 import find_python38

ENDPOINT_ROOT = Path(__file__).resolve().parents[1] / "src" / "hopcopy" / "endpoint"


def _allowed_module(name: str) -> bool:
    return (
        name.split(".", 1)[0] in sys.stdlib_module_names
        or name == "hopcopy.endpoint"
        or name.startswith("hopcopy.endpoint.")
    )


def find_forbidden_imports(source: str, package: str = "hopcopy.endpoint") -> list[str]:
    """Return imported module names outside the standard library and endpoint package."""
    forbidden = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            forbidden.extend(alias.name for alias in node.names if not _allowed_module(alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                try:
                    name = importlib.util.resolve_name("." * node.level + (node.module or ""), package)
                except ImportError:
                    name = f"relative import beyond {package}"
            else:
                name = node.module or ""
            if not _allowed_module(name):
                forbidden.append(name)
    return forbidden


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("import json\n", [], id="import-stdlib"),
        pytest.param("import hopcopy.endpoint.loader\n", [], id="import-endpoint"),
        pytest.param("import hopcopy\n", ["hopcopy"], id="import-package-root"),
        pytest.param("from pathlib import Path\n", [], id="from-stdlib"),
        pytest.param("from . import loader\n", [], id="from-relative-endpoint"),
        pytest.param("from hopcopy.endpoint import loader\n", [], id="from-endpoint"),
        pytest.param("from hopcopy.common import output\n", ["hopcopy.common"], id="from-common"),
        pytest.param("from hopcopy import cli\n", ["hopcopy"], id="from-package-root"),
    ],
)
def test_import_checker(source, expected):
    assert find_forbidden_imports(source) == expected


def test_endpoint_files_compile_on_python38():
    files = sorted(ENDPOINT_ROOT.rglob("*.py"))
    assert files, f"no endpoint Python files found under {ENDPOINT_ROOT}"

    python38 = find_python38()
    version = subprocess.run(
        [python38, "-c", "import sys; print('{}.{}'.format(*sys.version_info[:2]))"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert version.returncode == 0, version.stderr
    assert version.stdout.strip() == "3.8", f"endpoint syntax checked with Python {version.stdout.strip()}"

    compile_script = (
        "import pathlib, sys\nfor name in sys.argv[1:]:\n    compile(pathlib.Path(name).read_bytes(), name, 'exec')\n"
    )
    result = subprocess.run(
        [python38, "-c", compile_script, *(str(path) for path in files)], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr

    for path in files:
        package_path = path.parent.relative_to(ENDPOINT_ROOT)
        package = "hopcopy.endpoint"
        if package_path.parts:
            package += "." + ".".join(package_path.parts)
        forbidden = find_forbidden_imports(path.read_text(encoding="utf-8"), package)
        assert not forbidden, f"{path.relative_to(ENDPOINT_ROOT)} imports outside hopcopy.endpoint: {forbidden}"
