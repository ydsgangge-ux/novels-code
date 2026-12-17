"""Test bootstrap.

``tests/support`` holds shared test doubles (the scripted model, snapshot
helper). Putting ``tests/`` on ``sys.path`` is what makes ``support.*``
importable without turning the test tree into an installable package.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)


@pytest.fixture(autouse=True)
def _stable_language():
    """测试按中文文案断言；固定语言，别让系统 locale 决定用例红绿。

    明确切英文的用例（tests/test_i18n_en.py）会自行 set_language("en")，
    并在结束后还原；这里只保证每个用例开始时是中文。
    """
    from gangge.i18n import set_language

    set_language("zh")
    yield
    set_language("zh")
