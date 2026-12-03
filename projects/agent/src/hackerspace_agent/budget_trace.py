import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

_LOG = logging.getLogger("hackerspace_agent.budget")
_source: ContextVar[str] = ContextVar("budget_trace_source", default="-")


@contextmanager
def correlate(source: str) -> Iterator[None]:
    token = _source.set(source)
    try:
        yield
    finally:
        _source.reset(token)


def trace(
    event: str,
    *,
    level: int = logging.INFO,
    error: BaseException | None = None,
    **fields: str | int,
) -> None:
    # Callers supply operation names, timings and status codes from known sources.
    # Exception messages can include provider responses or credentials.
    if error is not None:
        fields["error_type"] = type(error).__name__
        frame = error.__traceback__
        if frame is not None:
            while frame.tb_next is not None:
                frame = frame.tb_next
            code = frame.tb_frame.f_code
            fields["error_at"] = f"{Path(code.co_filename).name}:{frame.tb_lineno}:{code.co_name}"
    _LOG.log(
        level,
        "event=%s source=%s %s",
        event,
        _source.get(),
        " ".join(f"{key}={value}" for key, value in fields.items()),
    )
