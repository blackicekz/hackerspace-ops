import logging
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic
from typing import Protocol

from hackerspace_agent.budget_trace import trace

type Json = None | bool | int | float | str | list[Json] | dict[str, Json]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict[str, Json]


@dataclass(frozen=True)
class ChatMessage:
    role: str
    text: str


@dataclass(frozen=True)
class Request:
    text: str
    receipt: dict[str, Json] | None = None
    history: tuple[ChatMessage, ...] = ()


@dataclass(frozen=True)
class Call:
    name: str
    arguments: dict[str, Json]
    provider_id: str


class Outcome(StrEnum):
    OK = "ok"
    CLARIFY = "clarify"
    WAIT = "wait"
    FORBIDDEN = "forbidden"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"


@dataclass(frozen=True)
class ToolResult:
    outcome: Outcome
    data: dict[str, Json]
    # Optional final presentation supplied by the trusted tool adapter, not the model.
    final_reply: str | None = None


@dataclass(frozen=True)
class Exchange:
    call: Call
    result: ToolResult


@dataclass(frozen=True)
class Reply:
    text: str


@dataclass(frozen=True)
class Unsupported:
    """The model could not map the request to any supported operation."""


class ModelUnavailable(RuntimeError):
    pass


class BudgetModel(Protocol):
    async def next_action(
        self,
        request: Request,
        context: dict[str, Json],
        tools: tuple[Tool, ...],
        exchanges: tuple[Exchange, ...],
    ) -> Call | Reply | Unsupported: ...


class BoundBackend(Protocol):
    """The transport binds actor, source and case before exposing this interface."""

    async def read_context(self) -> dict[str, Json]: ...

    async def execute(self, call: Call) -> ToolResult: ...

    async def report_inability(self, reason: Outcome) -> None: ...


@dataclass(frozen=True)
class TurnResult:
    reply: str
    exchanges: tuple[Exchange, ...]
    inability: Outcome | None = None


_TERMINAL_OUTCOMES = frozenset({Outcome.FORBIDDEN, Outcome.UNSUPPORTED, Outcome.FAILED})
_FAILURE_REPLIES = {
    Outcome.FORBIDDEN: "Эта операция недоступна для вашей роли.",
    Outcome.UNSUPPORTED: "Я пока не умею выполнять такой запрос.",
    Outcome.FAILED: "Не удалось завершить запрос.",
}


class BudgetLoop:
    def __init__(self, model: BudgetModel, tools: tuple[Tool, ...], *, max_steps: int = 8) -> None:
        if max_steps <= 0:
            raise ValueError("max_steps must be positive")
        self._model = model
        self._tools = tools
        self._tool_names = frozenset(tool.name for tool in tools)
        self._max_steps = max_steps

    async def compose_confirmation(
        self, request: Request, confirmation: dict[str, Json]
    ) -> str | None:
        return await self.compose_short_reply(
            request, {"receipt_confirmation_notice": confirmation}
        )

    async def compose_short_reply(self, request: Request, context: dict[str, Json]) -> str | None:
        try:
            action = await self._model.next_action(request, context, (), ())
        except ModelUnavailable as error:
            trace("confirmation_notice.model_error", level=logging.WARNING, error=error)
            return None
        if isinstance(action, Reply) and action.text.strip():
            return action.text.strip()
        trace("confirmation_notice.model_no_reply", level=logging.WARNING)
        return None

    async def run(self, request: Request, backend: BoundBackend) -> TurnResult:
        exchanges: list[Exchange] = []
        reason = Outcome.FAILED
        cause = "step_limit"
        stage = "context"
        step = 0
        trace("context.start")
        try:
            context = await backend.read_context()
            trace("context.complete")
            for step in range(1, self._max_steps + 1):
                stage = "model"
                started = monotonic()
                trace("model.start", step=step)
                action = await self._model.next_action(
                    request, context, self._tools, tuple(exchanges)
                )
                trace(
                    "model.complete",
                    step=step,
                    action=type(action).__name__,
                    elapsed_ms=int((monotonic() - started) * 1000),
                )
                if isinstance(action, Reply):
                    return TurnResult(action.text, tuple(exchanges))
                if isinstance(action, Unsupported):
                    reason, cause = Outcome.UNSUPPORTED, "model_declined"
                    break
                if action.name not in self._tool_names:
                    reason, cause = Outcome.UNSUPPORTED, "unknown_tool"
                    break
                stage = "backend"
                started = monotonic()
                trace("tool.start", step=step, tool=action.name)
                result = await backend.execute(action)
                trace(
                    "tool.complete",
                    step=step,
                    tool=action.name,
                    outcome=result.outcome,
                    elapsed_ms=int((monotonic() - started) * 1000),
                )
                exchanges.append(Exchange(action, result))
                if result.outcome in _TERMINAL_OUTCOMES:
                    reason, cause = result.outcome, "backend_outcome"
                    break
                if result.final_reply is not None:
                    return TurnResult(result.final_reply, tuple(exchanges))
        except PermissionError as error:
            reason, cause = Outcome.FORBIDDEN, "permission_denied"
            trace("step.error", level=logging.WARNING, stage=stage, step=step, error=error)
        except ModelUnavailable as error:
            reason, cause = Outcome.FAILED, "model_unavailable"
            trace("step.error", level=logging.ERROR, stage=stage, step=step, error=error)
        except Exception as error:
            trace("step.error", level=logging.ERROR, stage=stage, step=step, error=error)
            raise
        trace(
            "turn.inability",
            level=logging.ERROR if reason is Outcome.FAILED else logging.WARNING,
            outcome=reason,
            cause=cause,
            step=step,
        )
        await backend.report_inability(reason)
        return TurnResult(_FAILURE_REPLIES[reason], tuple(exchanges), reason)
