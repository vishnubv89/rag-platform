"""
Action registry — maps action_type strings to async callables.

An action callable receives (params: dict, state: AgentState) and returns
ActionResult(success, message, data).

Each action also has a `prepare` callable that validates the parameters and fills
in every default *before* the user is asked to confirm.  It returns
(params, destination) and must not change anything externally.
"""
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Coroutine

from rag_chatbot.agent.state import AgentState  # forward-ref OK


@dataclass
class ActionResult:
    success: bool
    message: str                    # human-readable outcome
    data: dict = field(default_factory=dict)  # structured response (ticket ID, link, etc.)


ActionFn = Callable[..., Coroutine[Any, Any, ActionResult]]

PrepareFn = Callable[..., Coroutine[Any, Any, tuple[dict, str]]]


class ActionError(ValueError):
    """The action cannot be run as requested; the message is shown to the user."""


@dataclass(frozen=True)
class ActionSpec:
    label: str
    prepare: PrepareFn
    run: ActionFn


_REGISTRY: dict[str, ActionSpec] = {}


def register_action(name: str, *, label: str, prepare: PrepareFn):
    def decorator(fn: ActionFn) -> ActionFn:
        _REGISTRY[name] = ActionSpec(label=label, prepare=prepare, run=fn)
        return fn
    return decorator


def get_action(name: str) -> ActionSpec:
    return _REGISTRY[name]


def text_param(
    params: dict, key: str, default: str = "", *, required: bool = False,
    pattern: str | None = None, max_len: int = 4000,
) -> str:
    """Read one scalar parameter as a string, validating it."""
    value = params.get(key)
    if value is not None and not isinstance(value, (str, int, float)):
        raise ActionError(f"{key} must be text.")
    value = str(value).strip() if value is not None else ""
    value = value or default
    if required and not value:
        raise ActionError(f"Please specify {key}.")
    if len(value) > max_len:
        raise ActionError(f"{key} is too long (limit {max_len} characters).")
    if value and pattern and not re.fullmatch(pattern, value):
        raise ActionError(f"{key} is not in the expected format.")
    return value


async def dispatch(action_type: str, params: dict, state: "AgentState") -> ActionResult:
    spec = _REGISTRY.get(action_type)
    if spec is None:
        return ActionResult(success=False, message=f"Unknown action: {action_type}")
    return await spec.run(params, state)


def available_actions() -> list[str]:
    return list(_REGISTRY)
