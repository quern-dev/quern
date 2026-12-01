"""Structured fields on quern's own log entries.

`LogEntry` already carried `category` and nothing on the server side populated
it, so every server entry arrived with `category=""` and "show me device
actions" was not a question anyone could ask. (The `/logs/query` endpoint could
not filter on it either -- the predicate existed only on the SSE stream. Both
halves were fixed together.)

This is the whole mechanism: standard `logging`, an `extra=` dict, and a
handler that reads it back out. No new transport, no parallel logger.

See docs/proposals/logging-spec.md for the category vocabulary and the level
policy. The short version: `category` is *what quern was doing*, while
`LogEntry.source` is *who produced the entry*. They collide by name -- there
is both a `proxy` category and a `LogSource.PROXY` -- and they mean different
things.
"""

from __future__ import annotations

import contextvars
import logging
import weakref
from typing import Final, Protocol

from server.session import current_session

#: The closed category vocabulary. A call site that does not fit one of these
#: is a reason to change this tuple in review, not to invent a string: a
#: category nobody else uses cannot be filtered on by anyone who does not
#: already know it exists.
CATEGORIES: Final[tuple[str, ...]] = (
    "device.action",      # any write to a device or an app on it
    "device.read",        # any read of device or app state
    "device.lifecycle",   # boot, shutdown, erase, resolve, claim, input repair
    "proxy",              # proxy control, certs, bypass, intercepts, flows
    "logs",               # log-stream control, filters, queries, plist watch
    "media",              # screenshot timeline, live preview, video
    "build",              # build orchestration and output parsing
    "knowledge",          # landmarks, screen identification, app knowledge
    "session",            # held sessions, reservations, pairing (#254)
    "server.lifecycle",   # startup, shutdown, port reclaim, updates
)

#: `extra=` keys are copied onto the LogRecord, and `Logger.makeRecord` raises
#: KeyError for anything that collides with an existing attribute. `process`
#: collides, and `category` does not -- but prefixing everything keeps us clear
#: of that list as it grows, and makes the call sites greppable.
_PREFIX: Final[str] = "quern_"

#: What an action can have done. `not_found` and `ambiguous` are answers, not
#: failures -- an element that is not on screen is a true result for the
#: question asked, and logging it as an error trains the reader to ignore
#: errors. `obstructed` is the same kind: the element is there, something else
#: is where its tap would land, and quern declined to tap it (#435).
#: `started` is the odd one out: it marks a *begin* entry, which carries no
#: duration because the action has not finished. It exists so that an action
#: that hangs still leaves a trace -- the completion entry never arrives, so
#: without this the trace shows nothing happened at all. Begin entries are
#: DEBUG, so the default trace stays one line per action.
#: `suspect` is the level policy's WARNING row as an outcome: quern did what
#: was asked and the result should not be trusted. Typing that reports success
#: into a field that is still empty is the case it was added for; a tap into a
#: device whose input services were taken is the same shape. It is distinct
#: from `failed`, which means the caller did not get what they asked for at
#: all, and logging it as an error would train the reader to ignore errors.
#: `cancelled` is distinct from `failed` on purpose. Quern cancels work when
#: the client disconnects -- that is what `_run_until_client_leaves` is for --
#: and an abandoned sweep is not a broken one. It may also be half-applied,
#: since input is not idempotent, so it is reported at WARNING rather than
#: INFO: something happened and the result is not to be trusted.
OUTCOMES: Final[tuple[str, ...]] = (
    "ok", "failed", "suspect", "cancelled", "not_found", "ambiguous", "obstructed",
    "started",
)


#: Which level an outcome is reported at. Anything absent is INFO.
_LEVEL_FOR_OUTCOME: Final[dict[str, int]] = {
    "failed": logging.ERROR,
    "suspect": logging.WARNING,
    "cancelled": logging.WARNING,
}


def log(
    logger: logging.Logger,
    level: int,
    msg: str,
    *args: object,
    category: str,
    udid: str | None = None,
    extra_fields: dict[str, object] | None = None,
    **kwargs: object,
) -> None:
    """Log with a category attached, so the entry can be filtered on later.

    `category` is keyword-only and required. A default would mean the
    uncategorised call is the convenient one, which is how the field ended up
    empty everywhere to begin with.
    """
    if category not in CATEGORIES:
        # Raising here would turn a logging mistake into an outage, and this
        # runs on paths that are already reporting a failure. Recording the
        # bad value keeps the entry and makes the mistake visible.
        logger.warning(
            "Unknown log category %r -- see server/logging_ext.CATEGORIES", category,
        )
    extra: dict[str, object] = {f"{_PREFIX}category": category}
    if udid:
        extra[f"{_PREFIX}udid"] = udid
    if extra_fields:
        extra.update(extra_fields)
    logger.log(level, msg, *args, extra=extra, **kwargs)  # type: ignore[arg-type]


def info(logger: logging.Logger, msg: str, *args: object, **kwargs: object) -> None:
    """One thing quern did that the user asked for."""
    log(logger, logging.INFO, msg, *args, **kwargs)  # type: ignore[arg-type]


def warning(logger: logging.Logger, msg: str, *args: object, **kwargs: object) -> None:
    """Quern did what was asked, and the result is probably not what the
    caller wanted -- a tap accepted by a device that discards it, say."""
    log(logger, logging.WARNING, msg, *args, **kwargs)  # type: ignore[arg-type]


def error(logger: logging.Logger, msg: str, *args: object, **kwargs: object) -> None:
    """The operation failed; the caller did not get what they asked for."""
    log(logger, logging.ERROR, msg, *args, **kwargs)  # type: ignore[arg-type]


def debug(logger: logging.Logger, msg: str, *args: object, **kwargs: object) -> None:
    """Only useful when reproducing a specific bug."""
    log(logger, logging.DEBUG, msg, *args, **kwargs)  # type: ignore[arg-type]


def action(
    logger: logging.Logger,
    action: str,
    *,
    category: str,
    udid: str,
    outcome: str,
    duration_ms: int,
    detail: str = "",
    started_monotonic: float | None = None,
    step: dict | None = None,
) -> None:
    """One entry per completed action -- the spine of the combined trace.

    Emitted from the API handler rather than the controller: the handler is
    the boundary that knows the outcome, already measures the duration, and
    is one layer. Controller methods call each other, so emitting there would
    double-count a single user-visible operation.

    `udid` must be the **resolved** device, not what the caller asked for. A
    trace keyed on the empty string because the caller omitted a udid does
    not join to anything, and "which device did this actually go to" is a
    question we have had to answer by hand more than once.
    """
    if outcome not in OUTCOMES:
        logger.warning(
            "Unknown action outcome %r -- see server/logging_ext.OUTCOMES", outcome,
        )
    message = f"{action} {outcome} in {duration_ms}ms"
    if udid:
        message += f" on {udid[:8]}"
    if detail:
        message += f" -- {detail}"
    log(
        logger,
        # An action that failed is an ERROR; one whose result is not to be
        # trusted is a WARNING; one that simply found nothing is neither --
        # `not_found` is an answer to the question that was asked.
        _LEVEL_FOR_OUTCOME.get(outcome, logging.INFO),
        "%s",
        message,
        category=category,
        udid=udid,
        extra_fields={
            f"{_PREFIX}action": action,
            f"{_PREFIX}outcome": outcome,
            f"{_PREFIX}duration_ms": duration_ms,
            f"{_PREFIX}started_monotonic": started_monotonic,
            # Read here, not passed in: every action is emitted inside the
            # request that asked for it, and threading the session through
            # each handler would be the kind of per-call-site duty that gets
            # forgotten on one of them.
            f"{_PREFIX}session": current_session(),
            # What the action did, to run again (#813); None for the rest.
            f"{_PREFIX}step": step,
        },
    )


def step_of(record: logging.LogRecord) -> dict | None:
    """The replay step an action record carries, or None (#813)."""
    step = getattr(record, f"{_PREFIX}step", None)
    return step if isinstance(step, dict) else None


def action_of(record: logging.LogRecord) -> str:
    """The action name a record carries, or ""."""
    return getattr(record, f"{_PREFIX}action", "") or ""


def outcome_of(record: logging.LogRecord) -> str:
    """The outcome a record carries, or ""."""
    return getattr(record, f"{_PREFIX}outcome", "") or ""


def duration_ms_of(record: logging.LogRecord) -> int | None:
    """The duration a record carries, or None."""
    return getattr(record, f"{_PREFIX}duration_ms", None)


def started_monotonic_of(record: logging.LogRecord) -> float | None:
    """When the action began, on time.monotonic(), or None."""
    return getattr(record, f"{_PREFIX}started_monotonic", None)


def category_of(record: logging.LogRecord) -> str:
    """The category a record carries, or "" -- the shape the handler needs."""
    return getattr(record, f"{_PREFIX}category", "") or ""


def session_of(record: logging.LogRecord) -> str:
    """The session an action record was made for, or "" (see server/session.py)."""
    return getattr(record, f"{_PREFIX}session", "") or ""


def udid_of(record: logging.LogRecord) -> str:
    """The resolved udid a record carries, or ""."""
    return getattr(record, f"{_PREFIX}udid", "") or ""


class ActionRecorder(Protocol):
    """What a caller needs from the action being recorded: somewhere to put
    the device it resolved.

    A Protocol rather than the concrete `ActionScope`, which lives in the API
    layer -- and the controller imports *this* module to record a device, so
    an import the other way would be a cycle. The contract is one field, and
    saying so in the type is better than `Any` and a comment.
    """

    udid: str


#: The action being recorded on this task, so the place that *decides* a
#: device can record it without every handler threading a parameter out.
#: A ContextVar rather than a global: requests interleave on one event loop,
#: and two concurrent boots would overwrite each other's device.
_CURRENT: contextvars.ContextVar[ActionRecorder | None] = contextvars.ContextVar(
    "quern_current_action", default=None,
)


class _NoAction:
    """Stand-in when nothing is recording, so call sites need no guard.

    Assigning `udid` on this is deliberately a no-op rather than an error:
    `resolve_udid` runs on paths with no action in progress -- from a test,
    from startup -- and must not care.
    """

    __slots__ = ()

    udid: str = ""

    def __setattr__(self, name: str, value: object) -> None:
        return


_NO_ACTION = _NoAction()


#: Told when a running action learns its device, as `(udid, action)`: the
#: start of the action, for all practical purposes, since resolving the
#: device is the first thing an action does. A recording with video asks
#: for a keyframe here, so every action is a seek point (#290, #364).
_ACTION_DEVICE_LISTENERS: list = []


def add_action_device_listener(listener) -> None:
    """Held weakly when it is a bound method, so an owner that goes away --
    a recording manager in a test, say -- drops out rather than living on."""
    ref = weakref.WeakMethod(listener) if hasattr(listener, "__self__") else (lambda: listener)
    _ACTION_DEVICE_LISTENERS.append(ref)


def remove_action_device_listener(listener) -> None:
    _ACTION_DEVICE_LISTENERS[:] = [r for r in _ACTION_DEVICE_LISTENERS
                                   if r() is not None and r() != listener]


def note_action_device(udid: str) -> None:
    """Tell listeners the current action now has a device. Nothing when no
    action is running; a listener that fails is logged, never raised into
    the action."""
    action = _CURRENT.get()
    if action is None or not udid:
        return
    live = [r for r in _ACTION_DEVICE_LISTENERS if r() is not None]
    _ACTION_DEVICE_LISTENERS[:] = live
    for ref in live:
        listener = ref()
        if listener is None:
            continue
        try:
            listener(udid, action)
        except Exception:  # noqa: BLE001 -- a listener must never break an action
            logging.getLogger(__name__).exception("An action-device listener failed")


def current_action() -> ActionRecorder:
    """The action being recorded, or a no-op stand-in."""
    return _CURRENT.get() or _NO_ACTION


def set_current_action(
    scope: ActionRecorder,
) -> contextvars.Token[ActionRecorder | None]:
    """Record the action for this task. Returns the token to reset with."""
    return _CURRENT.set(scope)


def reset_current_action(
    token: contextvars.Token[ActionRecorder | None],
) -> None:
    """Restore whatever was current before, so nesting cannot leak."""
    _CURRENT.reset(token)


def clear_current_action() -> None:
    """No action is current in this task from here on. For background work
    an action started: a task copies its creator's context, so without this
    it carries that action -- long finished -- for as long as it runs."""
    _CURRENT.set(None)
