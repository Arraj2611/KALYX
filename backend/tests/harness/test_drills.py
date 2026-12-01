"""The drill catalogue and runner: twelve drills, each tied to at least one marked test."""

import pytest

from harness.drills import DRILLS, collect_drill_tests, run_drills


def test_the_catalogue_has_twelve_drills_and_only_s9_is_pending():
    assert list(DRILLS) == [f"S{n}" for n in range(1, 13)]
    assert [d.id for d in DRILLS.values() if d.status == "pending"] == ["S9"]
    assert {d.id for d in DRILLS.values() if d.status == "new"} == {"S4", "S5", "S7"}
    assert all(d.title and d.invariant for d in DRILLS.values())


def test_every_covered_or_new_drill_has_at_least_one_test():
    found = collect_drill_tests()

    missing = [d.id for d in DRILLS.values() if d.status != "pending" and not found.get(d.id)]
    assert missing == []
    assert set(found) <= set(DRILLS)
    assert all(node.startswith("tests/") and "::" in node and "\\" not in node for nodes in found.values() for node in nodes)


def test_run_drills_marks_s9_pending_not_passed():
    assert run_drills(ids=["S9"]) == {"S9": "pending"}


def test_run_drills_rejects_an_unknown_drill_id():
    with pytest.raises(ValueError):
        run_drills(ids=["S99"])


# ---- the pass/fail mapping ------------------------------------------------------------------------------------------

import textwrap

import harness.drills as drills_module
from harness.drills import DrillSpec, _node_messages, _node_outcomes, format_report, main


def junit(tmp_path, cases):
    """A hand-written junit report: ``cases`` is a list of (classname, name, child) with child None, "failure", "error" or "skipped"."""
    body = "".join(
        f'<testcase classname="{c}" name="{n}">' + (f'<{k} message="{k} happened"/>' if k else "") + "</testcase>"
        for c, n, k in cases
    )
    path = tmp_path / "junit.xml"
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{body}</testsuite></testsuites>', encoding="utf-8")
    return path


def test_node_outcomes_maps_failure_error_and_skip_to_not_passed(tmp_path):
    path = junit(
        tmp_path,
        [("tests.t", "test_ok", None), ("tests.t", "test_bad", "failure"), ("tests.t", "test_err", "error"), ("tests.t", "test_skip", "skipped")],
    )

    assert _node_outcomes(path) == {
        ("tests.t", "test_ok"): True,
        ("tests.t", "test_bad"): False,
        ("tests.t", "test_err"): False,
        ("tests.t", "test_skip"): False,
    }
    assert _node_messages(path)[("tests.t", "test_bad")] == ["test_bad [failure]: failure happened"]


def test_a_parametrized_test_passes_only_if_every_case_passes(tmp_path):
    path = junit(
        tmp_path,
        [("tests.t", "test_p[a]", None), ("tests.t", "test_p[b]", "failure"), ("tests.t", "test_p[c]", None), ("tests.t", "test_q[a]", None)],
    )

    outcomes = _node_outcomes(path)

    assert outcomes[("tests.t", "test_p")] is False  # one failing case sinks the function, whatever the order
    assert outcomes[("tests.t", "test_q")] is True


@pytest.fixture
def mini_suite(tmp_path, monkeypatch):
    """A throwaway backend dir whose tests/ holds marked tests; the runner is pointed at it.

    Every child pytest costs about ten seconds of start-up on this machine, so each test below runs one child.
    """
    (tmp_path / "tests").mkdir()
    monkeypatch.setattr(drills_module, "BACKEND_DIR", tmp_path)
    monkeypatch.setattr(drills_module, "TESTS_DIR", tmp_path / "tests")
    names = {"S1": "covered", "S2": "covered", "S3": "covered", "S4": "covered", "S5": "covered", "S9": "pending"}
    monkeypatch.setattr(drills_module, "DRILLS", {i: DrillSpec(i, f"title {i}", "inv", status) for i, status in names.items()})

    def write(source, name="test_mini.py"):
        (tmp_path / "tests" / name).write_text(textwrap.dedent(source), encoding="utf-8")

    return write


def test_run_drills_passes_a_green_drill_end_to_end():
    assert run_drills(ids=["S10"]) == {"S10": "passed"}


def test_every_outcome_is_mapped_and_failure_messages_are_kept(mini_suite, monkeypatch):
    mini_suite(
        """
        import pytest

        @pytest.mark.drill("S1")
        def test_holds():
            pass

        @pytest.mark.drill("S2")
        def test_breaks():
            assert 1 == 2, "the invariant broke"

        @pytest.mark.drill("S3")
        @pytest.mark.skip(reason="not today")
        def test_skipped():
            pass

        @pytest.mark.drill("S4")
        @pytest.mark.parametrize("n", [1, 2, 3])
        def test_one_case_fails(n):
            assert n != 2
        """
    )  # S5 has no marked test and S9 is pending
    real = drills_module._scan()
    # a drill whose node ran but is absent from the report (here: filed under a classname the report does not have)
    monkeypatch.setattr(drills_module, "_scan", lambda: real + [("S5", "tests/test_mini.py::test_holds", "tests.elsewhere")])
    details = {}

    results = run_drills(timeout_s=120, details=details)

    assert results == {"S1": "passed", "S2": "failed", "S3": "failed", "S4": "failed", "S5": "failed", "S9": "pending"}
    assert "the invariant broke" in details["S2"] and "not today" in details["S3"]
    assert "test_one_case_fails[2] [failure]" in details["S4"]
    assert "test_holds: not in the pytest report" in details["S5"]



def test_a_drill_whose_marked_test_is_gone_is_no_test(mini_suite):
    mini_suite("import pytest" + chr(10))  # nothing is marked, and no child is started

    assert run_drills(ids=["S1", "S9"]) == {"S1": "no_test", "S9": "pending"}


def test_a_child_that_crashes_before_writing_a_report_is_failed_and_its_output_is_kept(mini_suite, tmp_path):
    mini_suite(
        """
        import pytest

        @pytest.mark.drill("S1")
        def test_never_reached():
            pass
        """
    )
    # a conftest that fails to import stops pytest before it writes a report
    (tmp_path / "conftest.py").write_text("raise RuntimeError('boom from conftest')" + chr(10), encoding="utf-8")
    details = {}

    assert run_drills(ids=["S1"], details=details) == {"S1": "failed"}
    assert "boom from conftest" in details["S1"]


def test_a_hung_drill_is_killed_at_the_timeout_and_failed(mini_suite):
    mini_suite(
        """
        import time
        import pytest

        @pytest.mark.drill("S1")
        def test_hangs():
            time.sleep(60)

        @pytest.mark.drill("S2")
        def test_fine():
            pass
        """
    )
    details = {}

    results = run_drills(ids=["S1", "S2"], timeout_s=20, details=details)

    assert results == {"S1": "failed", "S2": "failed"}  # both were in the run that was killed
    assert "timed out after 20s" in details["S1"]


def test_main_prints_the_failure_detail_under_the_failed_drill_and_exits_1(mini_suite, capsys):
    mini_suite(
        """
        import pytest

        @pytest.mark.drill("S1")
        def test_breaks():
            assert 1 == 2, "the invariant broke"
        """
    )

    exit_code = main(["--timeout-seconds", "120"])

    out = capsys.readouterr()
    lines = out.out.splitlines()
    assert exit_code == 1
    assert lines[0].startswith("S1  failed") and "the invariant broke" in out.out.split("S1  failed", 1)[1]
    assert any(line.startswith("S9  pending") for line in lines)
    assert "S2  no_test" in out.out and "drills not green: S1, S2, S3, S4, S5" in out.err


def test_format_report_lists_details_only_under_failed_drills():
    text = format_report({"S1": "passed", "S4": "failed"}, {"S1": "ignored", "S4": "line one" + chr(10) + "line two"})

    assert "ignored" not in text
    assert text.splitlines()[-2:] == ["      line one", "      line two"]


def test_the_drill_child_runs_like_the_mutation_child():
    from harness.drills import _PLUGIN_ARGS, _child_env

    assert _child_env()["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
    assert _PLUGIN_ARGS == ["-p", "pytest_asyncio.plugin"]


def test_the_exit_under_halt_tests_are_marked_s1():
    found = collect_drill_tests()["S1"]

    assert "tests/agents/test_core_cycle.py::test_halt_does_not_stop_the_stop_loss" in found
    assert "tests/agents/test_guardian.py::test_guardian_allows_exit_when_halted" in found
