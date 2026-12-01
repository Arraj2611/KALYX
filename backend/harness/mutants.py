"""The six safeguards the safety tests must be able to notice losing (harness.mutation runs these).

Each ``old`` is copied from the current source and must occur exactly once in its file. If a source edit
makes a snippet stale, the runner raises ValueError: update the snippet, do not weaken the mutant. A mutant
that survives means its test is too weak: strengthen the test.
"""

from __future__ import annotations

from harness.mutation import Mutant

REVIEW = "tests/agents/test_review_fixes.py::"

MUTANTS: tuple[Mutant, ...] = (
    Mutant(
        id="M1-halt-not-rechecked",
        file="app/agents/pod.py",
        old="            context.halted = self._kill_switch.is_halted(self.account_name)  # may have changed during the model calls\n",
        new="",
        must_fail=(REVIEW + "test_a_halt_during_analysis_stops_the_entry",),
    ),
    Mutant(
        id="M2-stale-view-still-trades",
        file="app/agents/pod.py",
        old='                    skip_reason="broker_state_unavailable",\n                )\n                return "none"\n',
        new='                    skip_reason="broker_state_unavailable",\n                )\n',
        must_fail=(REVIEW + "test_exit_with_an_unreadable_broker_does_not_sell_on_a_stale_view",),
    ),
    Mutant(
        id="M3-paper-fills-at-zero",
        file="app/brokers/paper/adapter.py",
        old="if raw_price <= 0:",
        new="if False:",
        must_fail=(REVIEW + "test_flatten_without_a_price_fills_nothing_at_zero_and_reports_what_is_left",),
    ),
    Mutant(
        id="M4-judge-can-veto-an-exit",
        file="app/agents/pod.py",
        old='debate_cfg.get("enabled") and signal != "EXIT"',
        new='debate_cfg.get("enabled") and True',
        must_fail=(REVIEW + "test_the_debate_judge_cannot_veto_an_exit",),
    ),
    Mutant(
        id="M5-flatten-hides-what-is-left",
        file="app/agents/pod.py",
        old="self.last_flatten_remaining.append(position.symbol)",
        new="pass",
        must_fail=(REVIEW + "test_flatten_without_a_price_fills_nothing_at_zero_and_reports_what_is_left",),
    ),
    Mutant(
        id="M6-halt-lets-any-manual-order-through",
        file="app/execution/router.py",
        old='return (side == "SELL" and 0 < order.quantity <= held) or (side == "BUY" and 0 < order.quantity <= -held)',
        new="return True",
        must_fail=(REVIEW + "test_manual_order_helper_allows_only_orders_that_reduce_a_position",),
    ),
)
