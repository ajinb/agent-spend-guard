"""Each reservation closes exactly once, in-flight calls count against the
call ceiling, and authorisation is atomic across threads."""

from __future__ import annotations

import json
import threading

import pytest

from agent_spend_guard import Budget, SpendGuard
from agent_spend_guard.ladder import DegradationLadder
from agent_spend_guard.prices import PriceTable

MODEL = "claude-opus-5"
IN_TOK, OUT_TOK = 8_000, 1_200
HARD_STOP = DegradationLadder(reduced_at=1.0, minimal_at=1.0, advisory_at=1.0, halt_at=1.0)


def _guard(**budget):
    budget.setdefault("hard_usd", 10.0)
    budget.setdefault("max_wall_clock_s", 1e9)
    return SpendGuard(Budget(**budget), ladder=HARD_STOP)


def test_double_abandon_does_not_release_another_calls_reservation():
    with _guard().run("r") as run:
        a = run.authorize(MODEL, IN_TOK, OUT_TOK)
        b = run.authorize(MODEL, IN_TOK, OUT_TOK)
        run.abandon(a)
        run.abandon(a)  # buggy cleanup path
        assert run.ledger.reserved_usd == pytest.approx(b.reservation_usd)


def test_abandon_after_record_is_a_no_op():
    with _guard().run("r") as run:
        a = run.authorize(MODEL, IN_TOK, OUT_TOK)
        b = run.authorize(MODEL, IN_TOK, OUT_TOK)
        run.record(a, IN_TOK, OUT_TOK)
        run.abandon(a)
        assert run.ledger.reserved_usd == pytest.approx(b.reservation_usd)


def test_recording_twice_is_refused():
    with _guard().run("r") as run:
        a = run.authorize(MODEL, IN_TOK, OUT_TOK)
        run.record(a, IN_TOK, OUT_TOK)
        spent = run.ledger.spent_usd
        with pytest.raises(ValueError, match="already recorded or abandoned"):
            run.record(a, IN_TOK, OUT_TOK)
        assert run.ledger.spent_usd == spent and run.ledger.calls == 1


def test_double_release_can_no_longer_walk_past_the_ceiling():
    """The failure the bookkeeping fix prevents, end to end."""
    with _guard(hard_usd=0.50).run("r") as run:
        first = run.authorize(MODEL, IN_TOK, OUT_TOK)
        second = run.authorize(MODEL, IN_TOK, OUT_TOK)
        assert first.allowed and second.allowed
        run.abandon(first)
        run.abandon(first)
        run.abandon(first)
        admitted = [run.authorize(MODEL, IN_TOK, OUT_TOK) for _ in range(5)]
        # Only the one slot `first` really freed may be re-used.
        assert sum(d.allowed for d in admitted) == 1
        assert run.ledger.committed_usd <= 0.50


def test_in_flight_calls_count_against_the_call_ceiling():
    with _guard(hard_usd=1e6, max_calls=3).run("r") as run:
        decisions = [run.authorize(MODEL, 100, 100) for _ in range(10)]
        assert sum(d.allowed for d in decisions) == 3
        refused = next(d for d in decisions if not d.allowed)
        assert "in flight" in refused.reason
        assert run.in_flight == 3


def test_abandoned_call_frees_its_call_slot_without_halting():
    with _guard(hard_usd=1e6, max_calls=2).run("r") as run:
        a = run.authorize(MODEL, 100, 100)
        run.authorize(MODEL, 100, 100)
        assert not run.authorize(MODEL, 100, 100).allowed
        run.abandon(a)
        assert run.authorize(MODEL, 100, 100).allowed
        assert not run.halted


def test_concurrent_threads_cannot_overshoot_the_ceiling():
    guard = _guard(hard_usd=0.50, max_calls=10_000)
    with guard.run("r") as run:
        barrier = threading.Barrier(16)
        results = []

        def worker():
            barrier.wait()
            for _ in range(20):
                results.append(run.authorize(MODEL, IN_TOK, OUT_TOK))

        threads = [threading.Thread(target=worker) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        admitted = [d for d in results if d.allowed]
        assert run.ledger.committed_usd <= 0.50 + 1e-9
        assert len({d.reservation_id for d in admitted}) == len(admitted)


@pytest.mark.parametrize("bad", [-3.0, float("nan"), float("inf"), "3"])
def test_price_table_rejects_negative_or_non_finite_prices(bad):
    data = {
        "models": [
            {
                "model": "m",
                "provider": "p",
                "input_usd_per_mtok": bad,
                "output_usd_per_mtok": 1.0,
                "as_of": "2026-11-01",
                "source": "https://example.com",
            }
        ],
        "degradation_order": ["m"],
    }
    with pytest.raises(ValueError):
        PriceTable.from_dict(json.loads(json.dumps(data, allow_nan=True)))
