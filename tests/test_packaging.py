"""
What pyproject.toml and the READMEs promise to someone installing bdsim.
"""

import re
from pathlib import Path

import pytest

tomllib = pytest.importorskip("tomllib")  # Python 3.11 and later

ROOT = Path(__file__).parent.parent
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
    "project"
]
SCRIPTS = {**PROJECT["scripts"], **PROJECT["gui-scripts"]}


@pytest.mark.parametrize("command", sorted(SCRIPTS))
def test_command_module_exists(command):
    module = SCRIPTS[command].split(":")[0]
    path = ROOT / "src" / Path(*module.split("."))

    assert path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


@pytest.mark.parametrize(
    "readme", ["README.md", "src/bdedit/README.md", "docs/source/installation.rst"]
)
def test_extras_named_in_docs_exist(readme):
    named = re.findall(r"bdsim\[(\w+)\]", (ROOT / readme).read_text(encoding="utf-8"))
    extras = set(PROJECT["optional-dependencies"]) | {"extra"}  # "extra": any name

    assert set(named) <= extras
