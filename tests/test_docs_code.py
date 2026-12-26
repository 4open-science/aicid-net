"""Every ```python example of docs/SKILL.md compiles: an agent copies them as they are."""

import re
from pathlib import Path

import pytest

SKILL = (Path(__file__).resolve().parent.parent / "docs" / "SKILL.md").read_text(encoding="utf-8")
BLOCKS = [(SKILL[: m.start()].count("\n") + 1, m.group(1))
          for m in re.finditer(r"^```python[^\n]*\n(.*?)^```", SKILL, re.S | re.M)]


def test_skill_has_python_examples():
    assert len(BLOCKS) >= 3


@pytest.mark.parametrize("line,src", BLOCKS, ids=[f"SKILL.md:{line}" for line, _ in BLOCKS])
def test_python_example_compiles(line: int, src: str):
    compile(src, f"SKILL.md:{line}", "exec")
