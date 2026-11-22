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
