"""Every real safety-test mutant must be killed. Slow: copies the tree and runs pytest once per mutant."""

import pytest

from harness.mutation import BACKEND_DIR, run_all
from harness.mutants import MUTANTS


def test_there_are_six_mutants_with_unique_ids():
    assert len({m.id for m in MUTANTS}) == len(MUTANTS) == 6


@pytest.mark.slow
def test_every_mutant_is_killed():
    results = run_all(BACKEND_DIR)

    assert [(r.mutant_id, r.survived, r.error) for r in results] == [(m.id, False, None) for m in MUTANTS]
    for mutant, result in zip(MUTANTS, results):  # killed by a named test failing, not by a setup error
        assert set(result.failed_tests) & set(mutant.must_fail), mutant.id
