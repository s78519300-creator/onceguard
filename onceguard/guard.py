"""Wrap side-effecting tools so an agent's retry can never apply the effect twice."""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .ledger import Ledger, Operation


class GuardError(Exception):
    """Base class. ``str(error)`` is written so it can be returned to the model as the tool result."""

    def __init__(self, message: str, operation: Operation) -> None:
        super().__init__(message)
        self.operation = operation


class EffectUnknown(GuardError):
    """The call was sent and no answer came back. The effect may or may not exist.

    ``phase`` is ``"pending"`` while nothing has confirmed either way, and
    ``"unresolved"`` once a verify lookup has run and found no record.
    """

    def __init__(self, message: str, operation: Operation, phase: str, retry_after: float = 0.0) -> None:
        super().__init__(message, operation)
        self.phase = phase
        self.retry_after = retry_after


class InFlight(GuardError):
    """Another worker is executing this exact operation right now."""


def _looks_like_lost_response(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    return any("timeout" in cls.__name__.lower() for cls in type(exc).__mro__)


def operation_key(tool: str, identity: dict[str, Any], scope: str = "") -> str:
    """Stable id for one business operation. Also used as the idempotency key."""
    canonical = json.dumps([tool, scope, identity], sort_keys=True, default=str, separators=(",", ":"))
    return "og_" + hashlib.sha256(canonical.encode()).hexdigest()[:32]


class Guard:
    def __init__(
        self,
        ledger: Ledger | str | Path = "onceguard.db",
        on_event: Callable[[str, Operation], None] | None = None,
    ) -> None:
        self.ledger = ledger if isinstance(ledger, Ledger) else Ledger(ledger)
        self.on_event = on_event

    def _emit(self, kind: str, key: str) -> None:
        if self.on_event:
            operation = self.ledger.get(key)
            if operation:
                self.on_event(kind, operation)

    def effect(
        self,
        identity: Iterable[str] | None = None,
        *,
        verify: Callable[..., Any] | None = None,
        name: str | None = None,
        scope: str | Callable[..., str] = "",
        key_param: str = "idempotency_key",
        provider_idempotent: bool = False,
        settle_seconds: float = 0.0,
        window_seconds: float | None = None,
        lease_seconds: float = 120.0,
        is_unknown: Callable[[BaseException], bool] = _looks_like_lost_response,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Decorate a tool that changes something in the outside world.

        identity: argument names that make two calls the same business
            operation (``["order_id", "amount"]``). Default: every argument.
        verify: a read-only lookup. It gets the same arguments (those it
            accepts) and returns the record if the effect exists, else ``None``.
        scope: extra text mixed into the key, such as a tenant or ticket id.
        key_param: if the tool has a parameter with this name, the operation
            key is passed in, so the provider can deduplicate too.
        provider_idempotent: set True only if the provider really deduplicates
            on that key. Then an unknown effect is retried with the same key.
        settle_seconds: how long after a lost response a verify result of
            "not found" is still too early to trust.
        window_seconds: after this long, a completed operation may run again.
        lease_seconds: how long a worker may hold an operation before it is
            assumed to have crashed.
        is_unknown: decides whether an exception means "response lost"
            (effect unknown) rather than "definitely failed".
        """
        fields = list(identity) if identity is not None else None

        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            signature = inspect.signature(fn)
            tool = name or fn.__name__
            takes_key = key_param in signature.parameters

            def bind(args: tuple, kwargs: dict) -> dict[str, Any]:
                bound = signature.bind_partial(*args, **kwargs)
                bound.apply_defaults()
                values = dict(bound.arguments)
                values.pop(key_param, None)
                return values

            def run_verify(values: dict[str, Any]) -> Any:
                params = inspect.signature(verify).parameters
                if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    return verify(**values)
                return verify(**{k: v for k, v in values.items() if k in params})

            def execute(key: str, values: dict[str, Any]) -> Any:
                call_values = {**values, key_param: key} if takes_key else values
                try:
                    result = fn(**call_values)
                except BaseException as exc:
                    if is_unknown(exc):
                        self.ledger.finish(key, "unknown", error=f"{type(exc).__name__}: {exc}")
                        self._emit("unknown", key)
                        return reconcile(key, values, just_happened=True, cause=exc)
                    self.ledger.finish(key, "failed", error=f"{type(exc).__name__}: {exc}")
                    self._emit("failed", key)
                    raise
                self.ledger.finish(key, "succeeded", result=result)
                self._emit("succeeded", key)
                return result

            def reconcile(key: str, values: dict[str, Any], just_happened: bool = False, cause: BaseException | None = None) -> Any:
                operation = self.ledger.get(key)
                waited = self.ledger.clock() - operation.updated_at
                settled = waited >= settle_seconds
                if verify is not None:
                    found = run_verify(values)
                    if found:
                        self.ledger.finish(key, "succeeded", result=found, source="verify")
                        self._emit("reconciled", key)
                        return found
                    if settled:
                        self.ledger.mark_verified_empty(key)
                if not settled:
                    raise EffectUnknown(
                        f"The outcome of '{tool}' is unknown: the request was sent and no answer came back. "
                        f"Do not call it again yet and do not tell the user it succeeded or failed. "
                        f"Check again in {max(settle_seconds - waited, 0):.0f} seconds.",
                        self.ledger.get(key), "pending", retry_after=max(settle_seconds - waited, 0.0),
                    ) from cause
                if provider_idempotent and takes_key and not just_happened:
                    if self.ledger.reclaim_unknown(key, lease_seconds):
                        self._emit("retry_same_key", key)
                        return execute(key, values)
                if verify is None and not just_happened:
                    detail = "There is no way to check it automatically."
                elif verify is None:
                    detail = "Nothing has confirmed it either way."
                else:
                    detail = "A lookup found no record of it, which does not prove it failed."
                raise EffectUnknown(
                    f"The outcome of '{tool}' is unknown: the request was sent and no answer came back. {detail} "
                    f"Do not call it again. Tell the user you cannot confirm the result and escalate to a person "
                    f"(operation {key}).",
                    self.ledger.get(key), "unresolved" if verify is not None else "pending",
                ) from cause

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                values = bind(args, kwargs)
                ident = values if fields is None else {field: values.get(field) for field in fields}
                where = scope(**values) if callable(scope) else scope
                key = operation_key(tool, ident, where)
                owned, operation = self.ledger.claim(key, tool, ident, where, lease_seconds, window_seconds)
                if owned:
                    return execute(key, values)
                if operation.state == "succeeded":
                    self._emit("replayed", key)
                    return operation.result
                if operation.state == "started":
                    raise InFlight(
                        f"'{tool}' is already running for these arguments. Do not call it again; wait for its result.",
                        operation,
                    )
                return reconcile(key, values)

            wrapper.onceguard_key = lambda *a, **k: operation_key(  # type: ignore[attr-defined]
                tool,
                bind(a, k) if fields is None else {field: bind(a, k).get(field) for field in fields},
                scope(**bind(a, k)) if callable(scope) else scope,
            )
            return wrapper

        return decorate

    def resolve(self, key: str, outcome: str, result: Any = None, note: str | None = None) -> Operation:
        """A person settles an unknown operation after checking the real system."""
        operation = self.ledger.get(key)
        if operation is None:
            raise KeyError(key)
        if operation.state not in ("unknown", "started"):
            raise ValueError(f"operation {key} is already {operation.state}")
        if outcome not in ("succeeded", "failed"):
            raise ValueError("outcome must be 'succeeded' or 'failed'")
        self.ledger.finish(key, outcome, result=result, error=note if outcome == "failed" else None, source="human")
        self._emit("resolved", key)
        return self.ledger.get(key)
