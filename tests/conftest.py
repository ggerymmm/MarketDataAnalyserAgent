"""Test configuration.

`live`-marked tests call real providers and the real Claude API, which costs
money and depends on market hours. They are skipped unless `--run-live` is passed,
so a bare `pytest` is always free, offline, and deterministic.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Make the package importable without an editable install.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-live",
        action="store_true",
        default=False,
        help="run tests marked `live` against real providers (costs money)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list) -> None:
    if config.getoption("--run-live"):
        return
    skip = pytest.mark.skip(reason="needs --run-live (hits real APIs, costs money)")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def require_anthropic_key() -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        pytest.skip("ANTHROPIC_API_KEY not set")
    return key
