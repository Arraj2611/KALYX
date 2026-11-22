"""The mutation runner: break one safeguard in a copy and check a named test notices.

A throwaway package under tmp_path (one function, one test) stands in for the real tree, so these run in a
few seconds. The real six mutants are exercised by the slow test in test_mutation_full.py.
"""

import pytest

from harness.mutation import Mutant, MutantResult, run_all, run_mutant

TARGET = "def add(a, b):\r\n    return a + b\r\n"
TEST = "from app.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
NODE = "tests/test_calc.py::test_add"


@pytest.fixture
def backend(tmp_path):
    root = tmp_path / "backend"
    (root / "app").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "harness").mkdir()
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "calc.py").write_bytes(TARGET.encode())
    (root / "tests" / "test_calc.py").write_text(TEST)
    return root


def mutant(old="a + b", new="a - b", **kw):
    return Mutant(id=kw.pop("id", "M0"), file="app/calc.py", old=old, new=new, must_fail=kw.pop("must_fail", (NODE,)))


def test_run_mutant_reports_killed_when_the_target_test_fails(backend, tmp_path):
    result = run_mutant(mutant(), backend, tmp_path / "work")

    assert isinstance(result, MutantResult)
    assert result.survived is False and result.error is None
    assert result.failed_tests == (NODE,)


def test_run_mutant_reports_survived_when_it_passes(backend, tmp_path):
    result = run_mutant(mutant(new="b + a"), backend, tmp_path / "work")

    assert result.survived is True and result.failed_tests == () and result.error is None


def test_old_snippet_must_occur_exactly_once(backend, tmp_path):
    with pytest.raises(ValueError, match="exactly once"):
        run_mutant(mutant(old="a"), backend, tmp_path / "w1")  # occurs many times
    with pytest.raises(ValueError, match="exactly once"):
        run_mutant(mutant(old="not in the file"), backend, tmp_path / "w2")  # occurs never


def test_the_real_tree_and_the_workdir_are_left_clean(backend, tmp_path):
    work = tmp_path / "work"

    run_mutant(mutant(), backend, work)

    assert (backend / "app" / "calc.py").read_bytes() == TARGET.encode()  # CRLF untouched, no mutation leaked
    assert not work.exists()


ENDINGS_TEST = r"""
def test_endings():
    data = open("app/calc.py", "rb").read()
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n")
"""


def test_a_mutation_keeps_the_file_line_endings(backend, tmp_path):
    (backend / "tests" / "test_endings.py").write_text(ENDINGS_TEST)

    result = run_mutant(mutant(must_fail=("tests/test_endings.py::test_endings",), new="a * b"), backend, tmp_path / "work")

    assert result.survived is True and result.error is None  # the endings test passes on the mutated copy: CRLF kept


def test_a_multiline_old_snippet_matches_a_crlf_file(backend, tmp_path):
    result = run_mutant(mutant(old="def add(a, b):\n    return a + b", new="def add(a, b):\n    return 0"), backend, tmp_path / "work")

    assert result.survived is False


def test_a_hanging_test_counts_as_an_error_not_a_kill(backend, tmp_path):
    (backend / "tests" / "test_calc.py").write_text("import time\n\n\ndef test_add():\n    time.sleep(60)\n")

    result = run_mutant(mutant(), backend, tmp_path / "work", timeout=2)

    assert result.error == "timeout" and result.survived is False


def test_baseline_failure_is_reported_as_an_error(backend, tmp_path):
    (backend / "app" / "calc.py").write_bytes(b"def add(a, b):\n    return 0\n")

    results = run_all(backend, [mutant(old="return 0", new="return 1")], tmp_root=tmp_path / "roots")

    assert [r.error for r in results] == ["baseline failed"]


def test_run_all_returns_one_result_per_mutant(backend, tmp_path):
    results = run_all(backend, [mutant(id="K"), mutant(id="S", new="b + a")], tmp_root=tmp_path / "roots")

    assert [(r.mutant_id, r.survived) for r in results] == [("K", False), ("S", True)]


FIXTURE_CONFTEST = "import pytest\nfrom app.calc import base\n\n\n@pytest.fixture\ndef value():\n    return base()\n"
FIXTURE_TEST = "def test_uses_the_fixture(value):\n    assert value == 5\n"


def test_a_mutant_that_breaks_a_fixture_is_an_error_not_a_kill(backend, tmp_path):
    (backend / "app" / "calc.py").write_bytes(b"def base():\n    return 5\n")
    (backend / "tests" / "conftest.py").write_text(FIXTURE_CONFTEST)
    (backend / "tests" / "test_fixture.py").write_text(FIXTURE_TEST)
    node = "tests/test_fixture.py::test_uses_the_fixture"

    result = run_mutant(
        Mutant("probe", "app/calc.py", "return 5", "raise RuntimeError('broken')", (node,)), backend, tmp_path / "work"
    )

    assert result.survived is False and result.failed_tests == ()  # the test never ran, it errored in setup
    assert result.error and "no must_fail test FAILED" in result.error and node in result.error


def test_a_kill_must_come_from_a_named_must_fail_test(backend, tmp_path):
    (backend / "tests" / "test_other.py").write_text("def test_other():\n    assert False\n")
    named = "tests/test_calc.py::test_add"

    result = run_mutant(mutant(new="b + a", must_fail=(named, "tests/test_other.py::test_other")), backend, tmp_path / "work")

    assert result.failed_tests == ("tests/test_other.py::test_other",) and result.error is None
    assert result.survived is False  # test_other is itself a must_fail node and failed: a genuine kill
