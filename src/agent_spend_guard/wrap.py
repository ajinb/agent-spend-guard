"""Drop-in guarded client: `run.wrap(client).messages.create(...)`.

The two-call protocol (`authorize` before, `record` or `abandon` after) is the
whole point of this package, and it is also easy to get subtly wrong at every
call site. `wrap` does it once:

    with guard.run("triage") as run:
        client = run.wrap(anthropic.Anthropic())        # or AsyncAnthropic()
        response = client.messages.create(model="claude-opus-5", max_tokens=1200,
                                          messages=[...])

Each `messages.create` call

1. estimates input tokens (conservatively, from the request size; override
   with `estimate_input_tokens=`),
2. `authorize`s against `max_tokens` as the output estimate, raising
   `BudgetExhausted` on a refusal,
3. sends the request with the model the guard chose (possibly a cheaper one
   down the ladder) and `max_tokens` capped at the tier's allowance,
4. `record`s the response's actual usage, or `abandon`s the reservation if
   the call raised.

Everything else on the client passes through untouched. Streaming is not
wrapped: a stream's usage is only known at the end, so use `authorize` and
`record` by hand around it.
"""

from __future__ import annotations

import inspect
import json
import math
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .guard import CallDecision, Run

#: Characters per token used by the default estimator. Real tokenizers average
#: closer to 4 for English; 3 errs toward over-estimating, which is the safe
#: direction for a ceiling check.
CHARS_PER_TOKEN = 3.0

Estimator = Callable[[dict[str, Any]], int]


def estimate_input_tokens(request: dict[str, Any]) -> int:
    """Conservative input-token estimate from the serialized request."""
    payload = {k: request.get(k) for k in ("system", "messages", "tools", "tool_choice")}
    return max(1, math.ceil(len(json.dumps(payload, default=str)) / CHARS_PER_TOKEN))


_default_estimator = estimate_input_tokens


def _actual_tokens(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage", None)

    def n(field: str) -> int:
        return int(getattr(usage, field, 0) or 0)

    # Cache reads and writes are billed input. Pricing them at the full input
    # rate over-reports cached calls slightly — the safe direction for a guard.
    return (
        n("input_tokens") + n("cache_read_input_tokens") + n("cache_creation_input_tokens"),
        n("output_tokens"),
    )


class _GuardedMessages:
    def __init__(self, messages: Any, run: Run, estimator: Estimator) -> None:
        self._messages = messages
        self._run = run
        self._estimator = estimator
        self._is_async = inspect.iscoroutinefunction(getattr(messages, "create", None))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._messages, name)

    def _prepare(self, kwargs: dict[str, Any]) -> tuple[CallDecision, dict[str, Any]]:
        from .guard import BudgetExhausted

        if kwargs.get("stream"):
            raise TypeError(
                "wrap() does not guard streaming calls; use run.authorize()/run.record() "
                "around the stream instead"
            )
        if "model" not in kwargs or "max_tokens" not in kwargs:
            raise TypeError("messages.create() needs model= and max_tokens= to be guarded")
        decision = self._run.authorize(
            kwargs["model"], self._estimator(kwargs), int(kwargs["max_tokens"])
        )
        if not decision.allowed:
            raise BudgetExhausted(f"{self._run.name}: {decision.reason}")
        sent = dict(kwargs)
        sent["model"] = decision.model
        sent["max_tokens"] = min(int(kwargs["max_tokens"]), decision.max_output_tokens)
        return decision, sent

    def create(self, **kwargs: Any) -> Any:
        if self._is_async:
            return self._acreate(**kwargs)
        decision, sent = self._prepare(kwargs)
        try:
            response = self._messages.create(**sent)
        except BaseException:
            self._run.abandon(decision)
            raise
        self._run.record(decision, *_actual_tokens(response))
        return response

    async def _acreate(self, **kwargs: Any) -> Any:
        decision, sent = self._prepare(kwargs)
        try:
            response = await self._messages.create(**sent)
        except BaseException:  # includes CancelledError: give the money back
            self._run.abandon(decision)
            raise
        self._run.record(decision, *_actual_tokens(response))
        return response


class GuardedClient:
    """Wraps an Anthropic (or Anthropic-shaped) client; see the module docstring."""

    def __init__(self, client: Any, run: Run, *, estimate_input_tokens: Estimator | None = None):
        self._client = client
        self.messages = _GuardedMessages(
            client.messages, run, estimate_input_tokens or _default_estimator
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)
