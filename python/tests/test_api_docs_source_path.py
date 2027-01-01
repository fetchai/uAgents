"""Source links keep subdirectories for nested modules (issue #720)."""

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

generate_api_docs = pytest.importorskip("generate_api_docs")


def test_nested_module_keeps_its_subdirectory():
    doc = Path("/repo/python/docs/api/python/src/uagents/experimental/dialogues/__init__.md")

    assert generate_api_docs.source_filepath(doc) == "experimental/dialogues/__init__.py"


def test_top_level_module_is_unchanged():
    doc = Path("/repo/python/docs/api/python/src/uagents/dialogues/__init__.md")

    assert generate_api_docs.source_filepath(doc) == "dialogues/__init__.py"


def test_plain_module_file():
    doc = Path("/repo/python/docs/api/python/src/uagents/agent.md")

    assert generate_api_docs.source_filepath(doc) == "agent.py"
