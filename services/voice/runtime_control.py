from __future__ import annotations

import asyncio
import json
import math
import re
import time
from collections import deque
from collections.abc import Sequence
from typing import Any

from services.voice.model_router import is_generic_appointment_request

STATE_MARKER = "PRISM_LINK_STATE:"


def parse_retry_delay_seconds(error_text: str, *, default: float = 1.0) -> float:
    """Extract Groq retry timing, preserving provider waits up to 30 seconds."""
    text = error_text or ""
    milliseconds = re.search(
        r"(?:retry-after-ms|try again in)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)ms", text, re.I
    )
    if milliseconds:
        return min(30.0, max(0.25, float(milliseconds.group(1)) / 1000.0))
    seconds = re.search(
        r"(?:retry-after|try again in)\s*[:=]?\s*([0-9]+(?:\.[0-9]+)?)s?", text, re.I
    )
    if seconds:
        return min(30.0, max(0.25, float(seconds.group(1))))
    return min(30.0, max(0.25, default))


class ModelCapacityExceeded(RuntimeError):
    """Raised when a live turn cannot safely fit inside the provider TPM window."""


class RollingModelTokenBudget:
    """Process-wide per-model rolling token admission control for live voice calls.

    Reservations include estimated prompt tokens and the requested completion cap.
    A small safety margin is kept below the provider's published TPM ceiling.
    """

    def __init__(
        self,
        *,
        tokens_per_minute: int = 7000,
        window_seconds: float = 60.0,
        max_wait_seconds: float = 1.5,
    ) -> None:
        self.tokens_per_minute = max(1, int(tokens_per_minute))
        self.window_seconds = max(1.0, float(window_seconds))
        self.max_wait_seconds = max(0.0, float(max_wait_seconds))
        self._usage: dict[str, deque[tuple[float, int]]] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def estimate_request_tokens(params: dict[str, Any]) -> int:
        payload = {
            "messages": params.get("messages") or [],
            "tools": params.get("tools") or [],
        }
        serialized = json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))
        prompt_estimate = math.ceil(len(serialized) / 3.2)
        completion_cap = params.get("max_completion_tokens") or params.get("max_tokens") or 256
        return max(1, prompt_estimate + int(completion_cap))

    async def reserve(self, model: str, estimated_tokens: int) -> float:
        """Reserve a rolling-window budget or fail quickly into safe voice fallback."""
        tokens = max(1, int(estimated_tokens))
        if tokens > self.tokens_per_minute:
            raise ModelCapacityExceeded(
                f"local_tpm_budget_exceeded: estimated request {tokens} exceeds "
                f"the {self.tokens_per_minute} TPM admission budget for {model}"
            )
        started = time.monotonic()
        deadline = started + self.max_wait_seconds
        while True:
            async with self._lock:
                now = time.monotonic()
                entries = self._usage.setdefault(model, deque())
                while entries and now - entries[0][0] >= self.window_seconds:
                    entries.popleft()
                used = sum(value for _, value in entries)
                if used + tokens <= self.tokens_per_minute:
                    entries.append((now, tokens))
                    return now - started
                wait_for_capacity = max(0.0, entries[0][0] + self.window_seconds - now)
            remaining = deadline - time.monotonic()
            if remaining <= 0 or wait_for_capacity > remaining:
                raise ModelCapacityExceeded(
                    f"local_tpm_budget_exceeded: {model} token admission budget is temporarily exhausted"
                )
            await asyncio.sleep(min(wait_for_capacity, remaining))


_INTENT_TOOL_ALLOWLISTS = {
    "booking": frozenset(
        {"get_salon_information", "check_availability", "book_appointment", "take_message"}
    ),
    "cancel": frozenset(
        {"get_salon_information", "find_appointments", "cancel_appointment", "take_message"}
    ),
    "reschedule": frozenset(
        {
            "get_salon_information",
            "find_appointments",
            "check_availability",
            "reschedule_appointment",
            "take_message",
        }
    ),
    "appointment_management": frozenset(
        {
            "get_salon_information",
            "find_appointments",
            "check_availability",
            "reschedule_appointment",
            "cancel_appointment",
            "take_message",
        }
    ),
    "message": frozenset({"get_salon_information", "take_message"}),
    "routing": frozenset({"get_salon_information", "take_message"}),
    "enquiry": frozenset({"get_salon_information", "take_message"}),
}


def select_voice_tool_schemas(
    tools: Sequence[dict[str, Any]],
    *,
    intent: str | None,
    routing_reason: str | None = None,
    latest_user_text: str | None = None,
) -> list[dict[str, Any]]:
    """Limit each classified turn to tools needed for that workflow.

    Unknown intents retain the complete tool set. Unrecognised schema entries are
    retained so future/provider tools cannot silently become unavailable.
    Tool handlers remain the authority for all consequential actions.
    """
    scope_intent = str(intent or "unknown").casefold()
    if routing_reason == "consequential_action_request":
        # Scope from the current caller request, not stale session intent. This
        # keeps the required action tools while avoiding the full schema payload.
        text = " ".join(str(latest_user_text or "").casefold().split())
        requested: set[str] = set()
        if re.search(
            r"\b(reschedul(?:e|ing)|resched|another time|different time|"
            r"move (?:it|my (?:appointment|booking))|"
            r"change (?:it|my (?:appointment|booking)))\b",
            text,
        ):
            requested.add("reschedule")
        if re.search(r"\b(cancel|cancellation)\b", text):
            requested.add("cancel")
        if re.search(r"\b(?:book|schedule|reserve)\b", text) or is_generic_appointment_request(
            text
        ):
            requested.add("booking")
        if len(requested) == 1:
            scope_intent = next(iter(requested))
        elif len(requested) > 1:
            scope_intent = (
                "appointment_management" if requested == {"cancel", "reschedule"} else "unknown"
            )
    if scope_intent == "unknown" and routing_reason == "salon_enquiry":
        scope_intent = "enquiry"
    allowed = _INTENT_TOOL_ALLOWLISTS.get(scope_intent)
    if allowed is None:
        return list(tools)
    known_tools = set().union(*_INTENT_TOOL_ALLOWLISTS.values())
    selected: list[dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") if isinstance(tool, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if not name or name not in known_tools or name in allowed:
            selected.append(tool)
    return selected


def is_rate_limit_error(error_text: str) -> bool:
    """Identify provider rate limits, not local admission-guard rejections."""
    text = (error_text or "").lower()
    return "429" in text or "rate limit" in text or "rate_limit_exceeded" in text


def is_local_tpm_budget_error(error_text: str) -> bool:
    """Identify requests rejected locally before reaching the LLM provider."""
    return "local_tpm_budget_exceeded" in (error_text or "").lower()


def is_generic_booking_request(text: str) -> bool:
    """Recognise clear booking-intent wording without relying on the LLM.

    This intentionally covers common conversational/STT variants such as
    ``I book in an appointment?`` (a frequent rendering of ``book an
    appointment``) while avoiding appointment-management phrases such as
    cancel/reschedule. The function only establishes booking intent; it never
    authorises a consequential action.
    """
    value = " ".join(str(text or "").split()).strip()
    if not value:
        return False

    lowered = value.casefold()
    if re.search(r"\b(?:cancel|resched(?:ule|uling)?|move|change)\b", lowered):
        return False

    patterns = (
        r"\b(?:can|could|would)\s+i\s+(?:please\s+)?(?:book|make|schedule|reserve)\b",
        r"\bi\s+(?:need|want|would\s+like)\s+to\s+(?:book|make|schedule|reserve)\b",
        r"\b(?:book|make|need|want|get)\s+(?:me\s+)?(?:in\s+)?(?:an?\s+)?appointment\b",
        r"\bi\s+book\s+(?:in\s+)?(?:an?\s+)?appointment\b",
        r"\bi\s+(?:need|want|would\s+like)\s+(?:to\s+)?(?:book|make)\b",
        r"\bi(?:'d|\s+would)\s+like\s+to\s+(?:book|schedule|reserve)\b",
        r"\b(?:schedule|reserve)\s+(?:me\s+)?(?:an?\s+)?appointment\b",
        r"\b(?:can|could|would)\s+you\s+(?:please\s+)?reserve\s+(?:a\s+)?(?:time|slot)\b",
        r"\bi(?:'d|\s+would|\s+want)\s+to\s+reserve\s+(?:a\s+)?(?:time|slot)\b",
        r"\bbook\s+(?:one|a|an)\s+(?:[\w'-]+(?:\s+[\w'-]+){0,2})",
        r"\bbook\s+me\s+in\b",
        r"\b(?:book|make)\s+(?:an?\s+)?booking\b",
    )
    return any(re.search(pattern, lowered, re.I) for pattern in patterns)


def has_explicit_appointment_management_request(text: str | None) -> bool:
    """Detect explicit cancellation/rescheduling wording, including mixed enquiry turns."""
    return bool(
        re.search(
            r"\b(?:cancel(?:lation)?|reschedul(?:e|ing)|resched|"
            r"move\s+(?:it|my\s+(?:appointment|booking)|the\s+(?:appointment|booking))|"
            r"change\s+(?:it|my\s+(?:appointment|booking)|the\s+(?:appointment|booking)))\b",
            " ".join(str(text or "").casefold().split()),
        )
    )


def has_explicit_new_intent(text: str | None) -> bool:
    """Detect a fresh non-reschedule intent that should supersede stale prompt state."""
    return bool(
        re.search(
            r"\b(book|booking|schedule|reserve|cancel|message|hours|open|closing|close|"
            r"price|cost|address|parking|services?|staff|speak to)\b",
            " ".join(str(text or "").casefold().split()),
        )
    )


def reset_stale_appointment_for_new_booking(call_session: Any, latest_user_text: str) -> bool:
    """Drop a previous management selection when the caller clearly starts a new booking."""
    if not is_generic_booking_request(latest_user_text):
        return False

    state = call_session.voice_state
    state.intent = "booking"
    state.appointment_id = None
    state.starts_at = None
    state.confirmed = False
    call_session.clear_voice_state_fields(
        "service", "staff", "caller_time_phrase", "customer_name", "customer_phone"
    )
    call_session.clear_booking_contact()
    call_session.clear_prepared_booking()
    call_session.clear_prepared_reschedule()
    call_session.clear_prepared_cancel()
    return True


def select_latest_caller_text(
    context_latest_user: str | None,
    recent_caller_transcripts: Sequence[str],
) -> str:
    """Choose the newest caller utterance across Pipecat event/frame ordering.

    In live WebRTC runs the ``on_user_turn_stopped`` callback can update the call
    session before a subsequently delivered ``LLMContextFrame`` has caught up. If
    that frame still ends with the previous caller turn, trusting it would regress
    the session (for example, treating ``K a r l`` as if the caller had said the
    prior ``Cow`` again). Conversely, when the context contains a brand-new caller
    turn that has not reached the event callback yet, that context turn should win.
    """
    context_text = " ".join(str(context_latest_user or "").split()).strip()
    recent = [" ".join(str(text or "").split()).strip() for text in recent_caller_transcripts]
    recent = [text for text in recent if text]
    if not recent:
        return context_text
    session_latest = recent[-1]
    if not context_text or context_text == session_latest:
        return session_latest
    if context_text in recent[:-1]:
        return session_latest
    return context_text


def compact_context_messages(
    messages: Sequence[dict[str, Any]],
    *,
    max_user_turns: int,
    state_summary: str | None = None,
) -> list[dict[str, Any]]:
    """Keep bounded recent dialogue while preserving complete tool exchanges.

    The cut point is always a user message, so assistant tool-call + tool-result pairs
    after that user turn remain together. Static developer messages are retained; the
    dynamic PRISM_LINK_STATE message is replaced rather than accumulated.
    """
    max_user_turns = max(1, int(max_user_turns))
    clean = [dict(message) for message in messages]
    static_developer = [
        message
        for message in clean
        if message.get("role") == "developer"
        and not str(message.get("content") or "").startswith(STATE_MARKER)
    ]
    dialogue = [message for message in clean if message.get("role") != "developer"]
    user_indexes = [i for i, message in enumerate(dialogue) if message.get("role") == "user"]
    if len(user_indexes) > max_user_turns:
        dialogue = dialogue[user_indexes[-max_user_turns] :]

    output = static_developer
    if state_summary:
        output.append({"role": "developer", "content": f"{STATE_MARKER} {state_summary}"})
    output.extend(dialogue)
    return output
