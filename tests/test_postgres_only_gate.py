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


URL = "postgresql://x@localhost/x"


@pytest.fixture
def gated(pytester, monkeypatch):
    """A project with this repo's gate and nothing else of its conftest."""
    source = CONFTEST.read_text(encoding="utf-8")
    start = source.index("#: The skip reason of a PostgreSQL-only test")
    end = source.index("@pytest.fixture", start)
    pytester.makeconftest("import os\nimport pytest\n" + source[start:end])
    pytester.makeini("[pytest]\nmarkers = postgres: needs PostgreSQL\n")

    def _run(cases, url, *args):
        pytester.makepyfile(cases)
        monkeypatch.setenv("STAPEL_TEST_DATABASE_URL", url)
        return pytester.runpytest("-p", "no:django", *args)

    return _run


@pytest.mark.parametrize("url, outcomes", [
    (URL, {"failed": 2, "skipped": 1}),
    ("", {"skipped": 3}),
])
def test_a_skipped_postgres_only_test_fails_when_the_url_is_set(gated, url, outcomes):
    gated(CASES, url).assert_outcomes(**outcomes)


PASSING = """
import pytest

@pytest.mark.postgres
def test_marked():
    pass

def test_ordinary():
    pass
"""


def test_a_deselected_postgres_only_test_fails_when_the_url_is_set(gated):
    """The default options deselect the marker, which no report ever shows."""
    result = gated(PASSING, URL, "-m", "not postgres")
    assert result.ret != 0
    result.stderr.fnmatch_lines(["*deselected*STAPEL_TEST_DATABASE_URL*test_marked*"])


@pytest.mark.parametrize("url, args, passed", [
    ("", ("-m", "not postgres"), 1),
    (URL, ("-m", ""), 2),
    (URL, ("-m", "postgres"), 1),
])
def test_the_gate_leaves_every_other_run_alone(gated, url, args, passed):
    result = gated(PASSING, url, *args)
    assert result.ret == 0
    assert result.parseoutcomes()["passed"] == passed
