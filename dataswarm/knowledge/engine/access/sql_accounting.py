"""Optional request-local SQL admission hook; execution never imports analysis."""
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

_admission: ContextVar[Callable[[], None] | None] = ContextVar("sql_admission", default=None)


class SQLAdmissionError(ValueError):
    """A request-local resource policy refused the read before execution."""


@contextmanager
def admission_scope(callback: Callable[[], None]) -> Iterator[None]:
    token = _admission.set(callback)
    try:
        yield
    finally:
        _admission.reset(token)


def consume_sql() -> None:
    callback = _admission.get()
    if callback is not None:
        callback()
