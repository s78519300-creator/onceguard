"""Wrap side-effecting tools so an agent's retry can never apply the effect twice."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .ledger import BaseLedger, Operation, open_ledger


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


class GroupBlocked(GuardError):
    """A different operation in the same group is still open, or was only just settled.

    ``operation`` is that earlier operation. ``phase`` is ``"running"``,
    ``"unconfirmed"`` (sent, outcome unknown), ``"just_confirmed"`` (this
    call's lookup found it) or ``"confirmed"`` (it was settled earlier, by a
    lookup or a person). In the last two nothing new was sent, and nothing
    will be until the caller acknowledges the earlier operation: pass
    ``acknowledge=<its key>`` on the next call, or call ``Guard.acknowledge``.
    Replaying the same request without that is refused again.
    """

    def __init__(self, message: str, operation: Operation, phase: str, attempted_key: str = "") -> None:
        super().__init__(message, operation)
        self.phase = phase
        self.attempted_key = attempted_key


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
        ledger: BaseLedger | str | Path = "onceguard.db",
        on_event: Callable[[str, Operation], None] | None = None,
    ) -> None:
        self.ledger = ledger if isinstance(ledger, BaseLedger) else open_ledger(ledger)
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
        group: Iterable[str] | None = None,
        scope: str | Callable[..., str] = "",
        key_param: str = "idempotency_key",
        ack_param: str = "acknowledge",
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
            If it has a parameter named like ``key_param``, it also gets the
            operation key, to look the record up by the reference the
            provider stored instead of by order or amount.
        group: argument names that tie related operations together
            (``["order_id"]``). While one operation in a group is running or
            unconfirmed, a *different* one in the same group is refused with
            ``GroupBlocked``, so a second agent cannot send a $40 refund on an
            order whose $42.50 refund is still an open question.
        scope: extra text mixed into the key, such as a tenant or ticket id.
        ack_param: name of the extra keyword a caller passes to say it has
            seen a confirmed earlier operation in the group. Its value is that
            operation's key. Add it to the tool schema you give the model.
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
        group_fields = list(group) if group is not None else None

        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            signature = inspect.signature(fn)
            tool = name or fn.__name__
            takes_key = key_param in signature.parameters
            # The acknowledgement is consumed here unless the tool has a parameter of that name.
            takes_ack = ack_param not in signature.parameters
            ledger = self.ledger

            def bind(args: tuple, kwargs: dict) -> dict[str, Any]:
                bound = signature.bind_partial(*args, **kwargs)
                bound.apply_defaults()
                values = dict(bound.arguments)
                values.pop(key_param, None)
                return values

            def describe(values: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
                ident = values if fields is None else {field: values.get(field) for field in fields}
                where = scope(**values) if callable(scope) else scope
                return operation_key(tool, ident, where), ident, where

            def group_key(values: dict[str, Any]) -> str:
                if not group_fields:
                    return ""
                return json.dumps({field: values.get(field) for field in group_fields}, sort_keys=True, default=str)

            def can_verify_from(values: dict[str, Any]) -> bool:
                """Whether a stored identity has every argument the lookup requires."""
                if verify is None:
                    return False
                for param in inspect.signature(verify).parameters.values():
                    positional = param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
                    needed = param.default is param.empty and param.name != key_param
                    if positional and needed and param.name not in values:
                        return False
                return True

            def run_verify(values: dict[str, Any], key: str) -> Any:
                # The lookup also gets the operation key if it asks for it, so it can
                # find the record by the reference the provider stored, not by guesswork.
                params = inspect.signature(verify).parameters
                offered = {**values, key_param: key}
                if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    return verify(**offered)
                return verify(**{k: v for k, v in offered.items() if k in params})

            # The logic below is written once as generators. Each ``yield``
            # hands a step to a driver: ("db", thunk) for a ledger call and
            # ("user", thunk) for the tool or the verify lookup. The sync
            # driver runs steps inline; the async driver awaits them.

            def emit(kind: str, key: str):
                if self.on_event:
                    operation = yield "db", lambda: ledger.get(key)
                    if operation:
                        self.on_event(kind, operation)

            def execute(key: str, values: dict[str, Any]):
                call_values = {**values, key_param: key} if takes_key else values
                try:
                    result = yield "user", lambda: fn(**call_values)
                except BaseException as exc:
                    if not isinstance(exc, Exception):
                        # Cancelled or interrupted mid-call: the request may be on the wire.
                        error = f"{type(exc).__name__}: interrupted"
                        yield "db", lambda: ledger.finish(key, "unknown", error=error)
                        raise
                    if is_unknown(exc):
                        error = f"{type(exc).__name__}: {exc}"
                        yield "db", lambda: ledger.finish(key, "unknown", error=error)
                        yield from emit("unknown", key)
                        return (yield from reconcile(key, values, just_happened=True, cause=exc))
                    error = f"{type(exc).__name__}: {exc}"
                    yield "db", lambda: ledger.finish(key, "failed", error=error)
                    yield from emit("failed", key)
                    raise
                yield "db", lambda: ledger.finish(key, "succeeded", result=result)
                yield from emit("succeeded", key)
                return result

            def reconcile(key: str, values: dict[str, Any], just_happened: bool = False, cause: BaseException | None = None):
                operation = yield "db", lambda: ledger.get(key)
                waited = ledger.clock() - operation.updated_at
                settled = waited >= settle_seconds
                if verify is not None:
                    found = yield "user", lambda: run_verify(values, key)
                    if found:
                        yield "db", lambda: ledger.finish(key, "succeeded", result=found, source="verify")
                        yield from emit("reconciled", key)
                        return found
                    if settled:
                        yield "db", lambda: ledger.mark_verified_empty(key)
                if not settled:
                    operation = yield "db", lambda: ledger.get(key)
                    raise EffectUnknown(
                        f"The outcome of '{tool}' is unknown: the request was sent and no answer came back. "
                        f"Do not call it again yet and do not tell the user it succeeded or failed. "
                        f"Check again in {max(settle_seconds - waited, 0):.0f} seconds.",
                        operation, "pending", retry_after=max(settle_seconds - waited, 0.0),
                    ) from cause
                if provider_idempotent and takes_key and not just_happened:
                    if (yield "db", lambda: ledger.reclaim_unknown(key, lease_seconds)):
                        yield from emit("retry_same_key", key)
                        return (yield from execute(key, values))
                if verify is None and not just_happened:
                    detail = "There is no way to check it automatically."
                elif verify is None:
                    detail = "Nothing has confirmed it either way."
                else:
                    detail = "A lookup found no record of it, which does not prove it failed."
                operation = yield "db", lambda: ledger.get(key)
                raise EffectUnknown(
                    f"The outcome of '{tool}' is unknown: the request was sent and no answer came back. {detail} "
                    f"Do not call it again. Tell the user you cannot confirm the result and escalate to a person "
                    f"(operation {key}).",
                    operation, "unresolved" if verify is not None else "pending",
                ) from cause

            def blocked_by(earlier: Operation, key: str):
                """Another operation in the group is open. Try to settle it, then refuse."""
                about = ", ".join(f"{name} {earlier.identity.get(name)!r}" for name in group_fields)
                what = json.dumps(earlier.identity, default=str)
                if earlier.state == "succeeded":
                    raise GroupBlocked(
                        f"An earlier '{tool}' for the same {about} was unconfirmed for a while and has since been confirmed "
                        f"as done ({what}, result {json.dumps(earlier.result, default=str)}). Nothing new was sent. "
                        f"Decide whether this new one is still wanted. If it is, call again with "
                        f"{ack_param}='{earlier.key}'. Calling again without it changes nothing.",
                        earlier, "confirmed", key,
                    )
                if earlier.state == "started":
                    raise GroupBlocked(
                        f"Another '{tool}' for the same {about} is running right now ({what}). "
                        f"Do not send a new one; wait for its result.",
                        earlier, "running", key,
                    )
                settled = ledger.clock() - earlier.updated_at >= settle_seconds
                if can_verify_from(earlier.identity):
                    found = yield "user", lambda: run_verify(earlier.identity, earlier.key)
                    if found:
                        yield "db", lambda: ledger.finish(earlier.key, "succeeded", result=found, source="verify")
                        yield from emit("reconciled", earlier.key)
                        confirmed = yield "db", lambda: ledger.get(earlier.key)
                        raise GroupBlocked(
                            f"An earlier '{tool}' for the same {about} was sent before and has just been confirmed as done "
                            f"({what}, result {json.dumps(found, default=str)}). Nothing new was sent. "
                            f"Decide whether this new one is still wanted. If it is, call again with "
                            f"{ack_param}='{earlier.key}'. Calling again without it changes nothing.",
                            confirmed, "just_confirmed", key,
                        )
                    if settled:
                        yield "db", lambda: ledger.mark_verified_empty(earlier.key)
                raise GroupBlocked(
                    f"An earlier '{tool}' for the same {about} was sent and is not confirmed ({what}). "
                    f"Do not send a new one: both could apply. Tell the user it is still being checked and escalate to a "
                    f"person (operation {earlier.key}).",
                    earlier, "unconfirmed", key,
                )

            def call(values: dict[str, Any], acknowledged: str | None = None):
                key, ident, where = describe(values)
                grouped = group_key(values)
                if acknowledged:
                    # Only a confirmed operation can be acknowledged. An acknowledgement
                    # sent while it is still open must not count later.
                    earlier = yield "db", lambda: ledger.get(acknowledged)
                    if earlier is not None and earlier.state == "succeeded":
                        yield "db", lambda: ledger.note_seen(acknowledged, key)
                owned, operation = yield "db", lambda: ledger.claim(
                    key, tool, ident, where, lease_seconds, window_seconds, grouped
                )
                if owned:
                    return (yield from execute(key, values))
                if operation.key != key:
                    return (yield from blocked_by(operation, key))
                if operation.state == "succeeded":
                    yield from emit("replayed", key)
                    return operation.result
                if operation.state == "started":
                    raise InFlight(
                        f"'{tool}' is already running for these arguments. Do not call it again; wait for its result.",
                        operation,
                    )
                return (yield from reconcile(key, values))

            def drive(steps):
                """Run the generator to completion, executing every step inline."""
                try:
                    _, thunk = next(steps)
                    while True:
                        try:
                            value = thunk()
                            if inspect.isawaitable(value):
                                if inspect.iscoroutine(value):
                                    value.close()
                                raise TypeError(f"'{tool}' or its verify lookup is async; decorate an 'async def' tool instead")
                        except BaseException as exc:
                            _, thunk = steps.throw(exc)
                        else:
                            _, thunk = steps.send(value)
                except StopIteration as done:
                    return done.value

            async def adrive(steps):
                """Same as ``drive`` for asyncio: ledger calls go to a thread, user code is awaited."""
                try:
                    kind, thunk = next(steps)
                    while True:
                        try:
                            if kind == "db":
                                # Shielded so a cancelled task still records what happened.
                                value = await asyncio.shield(asyncio.to_thread(thunk))
                            else:
                                value = thunk()
                                if inspect.isawaitable(value):
                                    value = await value
                        except BaseException as exc:
                            kind, thunk = steps.throw(exc)
                        else:
                            kind, thunk = steps.send(value)
                except StopIteration as done:
                    return done.value

            if inspect.iscoroutinefunction(fn):

                @functools.wraps(fn)
                async def wrapper(*args: Any, **kwargs: Any) -> Any:
                    acknowledged = kwargs.pop(ack_param, None) if takes_ack else None
                    return await adrive(call(bind(args, kwargs), acknowledged))

            else:

                @functools.wraps(fn)
                def wrapper(*args: Any, **kwargs: Any) -> Any:
                    acknowledged = kwargs.pop(ack_param, None) if takes_ack else None
                    return drive(call(bind(args, kwargs), acknowledged))

            wrapper.onceguard_key = lambda *a, **k: describe(bind(a, k))[0]  # type: ignore[attr-defined]
            return wrapper

        return decorate

    def acknowledge(self, blocked: GroupBlocked) -> None:
        """Record that the caller has seen a confirmed earlier operation and still wants the new one.

        Same effect as passing ``acknowledge=blocked.operation.key`` on the next call.
        """
        if blocked.phase not in ("confirmed", "just_confirmed"):
            raise ValueError(f"nothing to acknowledge while the earlier operation is {blocked.phase}")
        self.ledger.note_seen(blocked.operation.key, blocked.attempted_key)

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
