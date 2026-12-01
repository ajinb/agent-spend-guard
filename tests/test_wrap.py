"""run.wrap(client): authorize -> call -> record/abandon, done for you."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent_spend_guard import Budget, BudgetExhausted, SpendGuard
from agent_spend_guard.ladder import DegradationLadder, Tier
from agent_spend_guard.wrap import estimate_input_tokens

MODEL = "claude-opus-5"
MSGS = [{"role": "user", "content": "why is checkout slow?"}]


def _response(model, inp=1000, out=200, cache_read=0):
    return SimpleNamespace(
        model=model,
        usage=SimpleNamespace(input_tokens=inp, output_tokens=out,
                              cache_read_input_tokens=cache_read,
                              cache_creation_input_tokens=0),
    )


class FakeMessages:
    def __init__(self, fail=None):
        self.calls: list[dict] = []
        self.fail = fail

    def create(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        return _response(kw["model"])

    def count_tokens(self, **kw):
        return SimpleNamespace(input_tokens=7)


class FakeAsyncMessages(FakeMessages):
    async def create(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        await asyncio.sleep(0)
        return _response(kw["model"])


def _client(messages):
    return SimpleNamespace(messages=messages, models=SimpleNamespace(list=lambda: ["m"]))


def _guard(hard=10.0, ladder=None, **budget):
    return SpendGuard(Budget(hard_usd=hard, max_wall_clock_s=1e9, **budget),
                      ladder=ladder or DegradationLadder())


def test_wrapped_call_is_authorized_sent_and_recorded():
    msgs = FakeMessages()
    with _guard().run("r") as run:
        resp = run.wrap(_client(msgs)).messages.create(model=MODEL, max_tokens=500, messages=MSGS)
        assert resp.model == MODEL
        assert run.ledger.calls == 1
        assert run.ledger.spent_usd > 0
        assert run.ledger.reserved_usd == 0
        assert run.in_flight == 0
        assert run.ledger.input_tokens == 1000 and run.ledger.output_tokens == 200


def test_cache_tokens_are_counted_as_input():
    class CachedMessages(FakeMessages):
        def create(self, **kw):
            return _response(kw["model"], inp=100, cache_read=900)

    with _guard().run("r") as run:
        run.wrap(_client(CachedMessages())).messages.create(model=MODEL, max_tokens=10,
                                                            messages=MSGS)
        assert run.ledger.input_tokens == 1000


def test_guard_downgrades_the_model_and_caps_output():
    msgs = FakeMessages()
    with _guard().run("r") as run:
        run._demote_to(Tier.MINIMAL)  # two steps down, output halved
        run.wrap(_client(msgs)).messages.create(model=MODEL, max_tokens=1000, messages=MSGS)
    sent = msgs.calls[0]
    assert sent["model"] == "claude-haiku-4-5"
    assert sent["max_tokens"] == 500
    assert sent["messages"] == MSGS  # everything else untouched


def test_refusal_raises_and_nothing_is_sent():
    msgs = FakeMessages()
    with _guard(hard=0.0001).run("r") as run, pytest.raises(BudgetExhausted):
        run.wrap(_client(msgs)).messages.create(model=MODEL, max_tokens=4000, messages=MSGS)
    assert msgs.calls == []


def test_failed_call_gives_the_reservation_back():
    msgs = FakeMessages(fail=ConnectionError("down"))
    with _guard().run("r") as run:
        with pytest.raises(ConnectionError):
            run.wrap(_client(msgs)).messages.create(model=MODEL, max_tokens=500, messages=MSGS)
        assert run.ledger.reserved_usd == 0 and run.in_flight == 0 and run.ledger.calls == 0


def test_async_client_is_guarded_too():
    async def main():
        msgs = FakeAsyncMessages()
        with _guard().run("r") as run:
            resp = await run.wrap(_client(msgs)).messages.create(model=MODEL, max_tokens=500,
                                                                 messages=MSGS)
            assert resp.model == MODEL and run.ledger.calls == 1

    asyncio.run(main())


def test_cancelled_async_call_gives_the_reservation_back():
    class Hang(FakeAsyncMessages):
        async def create(self, **kw):
            await asyncio.sleep(10)

    async def main():
        with _guard().run("r") as run:
            task = asyncio.create_task(
                run.wrap(_client(Hang())).messages.create(model=MODEL, max_tokens=500,
                                                          messages=MSGS)
            )
            await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert run.ledger.reserved_usd == 0 and run.in_flight == 0

    asyncio.run(main())


def test_streaming_and_incomplete_requests_are_refused():
    with _guard().run("r") as run:
        client = run.wrap(_client(FakeMessages()))
        with pytest.raises(TypeError, match="stream"):
            client.messages.create(model=MODEL, max_tokens=10, messages=MSGS, stream=True)
        with pytest.raises(TypeError, match="max_tokens"):
            client.messages.create(model=MODEL, messages=MSGS)


def test_everything_else_passes_through():
    with _guard().run("r") as run:
        client = run.wrap(_client(FakeMessages()))
        assert client.models.list() == ["m"]
        assert client.messages.count_tokens(model=MODEL, messages=MSGS).input_tokens == 7


def test_custom_estimator_is_used():
    seen = []

    def est(request):
        seen.append(request["model"])
        return 5

    with _guard().run("r") as run:
        run.wrap(_client(FakeMessages()), estimate_input_tokens=est).messages.create(
            model=MODEL, max_tokens=10, messages=MSGS
        )
    assert seen == [MODEL]


def test_default_estimate_errs_high():
    text = "word " * 400  # ~400 real tokens
    assert estimate_input_tokens({"messages": [{"role": "user", "content": text}]}) >= 600


def test_halted_run_stops_a_loop_cleanly():
    msgs = FakeMessages()
    stop_at_once = DegradationLadder(reduced_at=1.0, minimal_at=1.0, advisory_at=1.0, halt_at=1.0)
    with _guard(hard=0.05, ladder=stop_at_once).run("r") as run:
        client = run.wrap(_client(msgs))
        made = 0
        with pytest.raises(BudgetExhausted):
            for _ in range(1000):
                client.messages.create(model=MODEL, max_tokens=200, messages=MSGS)
                made += 1
        assert run.ledger.committed_usd <= 0.05 + 0.05  # one call may land past the estimate
        assert made == len(msgs.calls) and made < 1000
