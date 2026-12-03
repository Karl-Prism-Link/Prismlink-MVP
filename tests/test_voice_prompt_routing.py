from types import SimpleNamespace

from apps.voice.prompt import build_voice_system_prompt_for_turn
from services.voice.model_router import route_voice_turn


def test_first_unknown_turn_routed_as_enquiry_selects_compact_prompt():
    decision = route_voice_turn(
        intent="unknown",
        service=None,
        starts_at=None,
        last_tool=None,
        last_tool_ok=None,
        confirmed=False,
        latest_user_text="What services do you offer?",
    )
    assert decision.reason == "salon_enquiry"

    tenant = SimpleNamespace(name="Test Salon")
    prompt = build_voice_system_prompt_for_turn(
        tenant,
        intent="unknown",
        default_prompt="FULL DEFAULT RECEPTIONIST PROMPT",
        routing_reason=decision.reason,
    )

    assert "ENQUIRIES AND CONTEXT" in prompt
    assert "FULL DEFAULT RECEPTIONIST PROMPT" not in prompt


def test_booking_prompt_is_not_replaced_by_enquiry_routing_reason():
    tenant = SimpleNamespace(name="Test Salon")
    prompt = build_voice_system_prompt_for_turn(
        tenant,
        intent="booking",
        default_prompt="FULL DEFAULT RECEPTIONIST PROMPT",
        routing_reason="booking_logic",
    )

    assert prompt == "FULL DEFAULT RECEPTIONIST PROMPT"


def test_tool_result_readback_keeps_persisted_enquiry_prompt():
    tenant = SimpleNamespace(name="Test Salon")
    prompt = build_voice_system_prompt_for_turn(
        tenant,
        intent="enquiry",
        default_prompt="FULL DEFAULT RECEPTIONIST PROMPT",
        routing_reason="tool_result_readback",
    )

    assert "ENQUIRIES AND CONTEXT" in prompt
    assert "FULL DEFAULT RECEPTIONIST PROMPT" not in prompt


def test_current_consequential_action_overrides_stale_enquiry_intent():
    tenant = SimpleNamespace(name="Test Salon")
    prompt = build_voice_system_prompt_for_turn(
        tenant,
        intent="enquiry",
        default_prompt="FULL DEFAULT RECEPTIONIST PROMPT",
        routing_reason="consequential_action_request",
    )

    assert prompt == "FULL DEFAULT RECEPTIONIST PROMPT"


def test_first_enquiry_persists_intent_through_tool_result_readback():
    from apps.voice.bot import _route_voice_context_turn

    session = SimpleNamespace(
        latest_caller_transcript="",
        voice_state=SimpleNamespace(
            intent="unknown",
            service=None,
            starts_at=None,
            last_tool=None,
            last_tool_ok=None,
            confirmed=False,
        ),
    )
    caller_messages = [{"role": "user", "content": "What services do you offer?"}]

    first_decision = _route_voice_context_turn(caller_messages, session)

    assert first_decision.reason == "salon_enquiry"
    assert session.voice_state.intent == "enquiry"

    tool_messages = [
        *caller_messages,
        {"role": "assistant", "tool_calls": [{"id": "call-1"}]},
        {"role": "tool", "name": "get_salon_information", "content": "Configured services"},
    ]
    readback_decision = _route_voice_context_turn(tool_messages, session)

    assert readback_decision.reason == "tool_result_readback"
    assert session.voice_state.intent == "enquiry"
