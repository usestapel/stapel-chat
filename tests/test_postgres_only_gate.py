"""A PostgreSQL-only test cannot skip its way through the PostgreSQL job."""
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

CONFTEST = Path(__file__).resolve().parent.parent / "conftest.py"

CASES = """
import pytest

@pytest.mark.postgres
def test_marked():
    pytest.skip("no server")

def test_by_reason():
    pytest.skip("needs a real Postgres (row locks)")

def test_ordinary():
    pytest.skip("optional sibling not installed")
"""


@pytest.mark.parametrize("url, outcomes", [
    ("postgresql://x@localhost/x", {"failed": 2, "skipped": 1}),
    ("", {"skipped": 3}),
])
def test_a_skipped_postgres_only_test_fails_when_the_url_is_set(
    pytester, monkeypatch, url, outcomes
):
    source = CONFTEST.read_text(encoding="utf-8")
    start = source.index("#: The skip reason of a PostgreSQL-only test")
    end = source.index("@pytest.fixture", start)
    pytester.makeconftest("import os\nimport pytest\n" + source[start:end])
    pytester.makeini("[pytest]\nmarkers = postgres: needs PostgreSQL\n")
    pytester.makepyfile(CASES)
    monkeypatch.setenv("STAPEL_TEST_DATABASE_URL", url)

    pytester.runpytest("-p", "no:django").assert_outcomes(**outcomes)
