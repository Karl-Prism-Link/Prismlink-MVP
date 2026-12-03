from services.voice.contact import is_explicit_affirmation, is_explicit_rejection
from services.voice.model_router import (
    ModelTier,
    confirmation_fastpath_action,
    flatten_tool_result_messages,
    route_voice_turn,
)
from services.voice.runtime_control import select_voice_tool_schemas
from services.voice.speech_cleanup import booking_success_speech


def decision(**overrides):
    values = {
        "intent": "unknown",
        "service": None,
        "starts_at": None,
        "last_tool": None,
        "last_tool_ok": None,
        "confirmed": False,
        "latest_user_text": "hello",
        "after_tool_result": False,
    }
    values.update(overrides)
    return route_voice_turn(**values)


def test_social_turn_uses_fast_model_without_tools():
    result = decision(latest_user_text="Thanks")
    assert result.tier is ModelTier.FAST
    assert result.use_tools is False


def test_tool_readback_flattens_tool_control_flow_before_no_tool_completion():
    messages = [
        {"role": "system", "content": "You are a receptionist."},
        {"role": "user", "content": "Check Wednesday at nine."},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "check_availability", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "check_availability", "content": "Wednesday 9 AM is available."},
    ]
    result = flatten_tool_result_messages(messages)
    assert not any(message.get("role") == "tool" for message in result)
    assert not any(message.get("tool_calls") for message in result)
    assert result[1] == messages[1]
    assert result[-1]["role"] == "system"
    assert "Wednesday 9 AM is available" in result[-1]["content"]
    assert "Do not call tools" in result[-1]["content"]


def test_tool_enabled_turn_keeps_existing_model_routing():
    fast = decision(intent="message", latest_user_text="message the salon")
    reasoning = decision(intent="booking", latest_user_text="Monday at two")
    assert fast.tier is ModelTier.FAST and fast.use_tools is True
    assert reasoning.tier is ModelTier.REASONING and reasoning.use_tools is True


def test_booking_date_time_uses_reasoning_model():
    result = decision(
        intent="booking",
        service="Men's Cut",
        latest_user_text="Monday at two o'clock",
    )
    assert result.tier is ModelTier.REASONING
    assert result.use_tools is True
    assert result.reason == "booking_date_time"


def test_resolved_service_short_reply_can_use_fast_model():
    result = decision(
        intent="booking",
        service="Men's Cut",
        latest_user_text="means cut",
    )
    assert result.tier is ModelTier.FAST
    assert result.use_tools is True


def test_management_always_uses_reasoning_model():
    result = decision(intent="cancel", latest_user_text="cancel my appointment")
    assert result.tier is ModelTier.REASONING
    assert result.use_tools is True


def test_verified_reschedule_slot_uses_fast_model_with_authoritative_tools():
    result = decision(
        intent="reschedule",
        last_tool="find_appointments",
        last_tool_ok=True,
        latest_user_text="I want to move it to Tuesday, 03:00.",
    )
    assert result.tier is ModelTier.FAST
    assert result.reason == "verified_reschedule_slot"
    assert result.use_tools is True


def test_management_tool_success_readback_uses_fast_model_without_tools():
    result = decision(
        intent="reschedule",
        last_tool="find_appointments",
        last_tool_ok=True,
        latest_user_text="0211112222",
        after_tool_result=True,
    )
    assert result.tier is ModelTier.FAST
    assert result.reason == "management_tool_readback"
    assert result.use_tools is False


def test_tool_continuation_cannot_chain_another_tool():
    result = decision(
        intent="booking",
        last_tool="check_availability",
        last_tool_ok=True,
        latest_user_text="Wednesday at nine",
        after_tool_result=True,
    )
    assert result.tier is ModelTier.FAST
    assert result.use_tools is False


def test_tool_failure_continuation_uses_reasoning_without_more_tools():
    result = decision(
        intent="booking",
        last_tool="check_availability",
        last_tool_ok=False,
        latest_user_text="Wednesday at nine",
        after_tool_result=True,
    )
    assert result.tier is ModelTier.REASONING
    assert result.use_tools is False


def test_prepared_booking_bare_yes_is_deterministic():
    text = "Yes."
    action = confirmation_fastpath_action(
        latest_user_text=text,
        has_prepared_booking=True,
        has_prepared_reschedule=False,
        has_prepared_cancel=False,
        is_affirmation=is_explicit_affirmation(text),
        is_rejection=is_explicit_rejection(text),
    )
    assert action == "booking_confirm"


def test_prepared_reschedule_bare_no_is_deterministic():
    text = "No."
    action = confirmation_fastpath_action(
        latest_user_text=text,
        has_prepared_booking=False,
        has_prepared_reschedule=True,
        has_prepared_cancel=False,
        is_affirmation=is_explicit_affirmation(text),
        is_rejection=is_explicit_rejection(text),
    )
    assert action == "reschedule_reject"


def test_mixed_no_with_new_time_is_not_swallowed_by_fastpath():
    text = "No, make it four."
    action = confirmation_fastpath_action(
        latest_user_text=text,
        has_prepared_booking=False,
        has_prepared_reschedule=True,
        has_prepared_cancel=False,
        is_affirmation=is_explicit_affirmation(text),
        is_rejection=is_explicit_rejection(text),
    )
    assert action is None


def test_booking_success_speech_uses_authoritative_result():
    assert (
        booking_success_speech(
            {"service": "Men's Cut", "spoken_start": "Monday 17 August 2026 at 2:00 PM"}
        )
        == "Your Men's Cut is booked for Monday 17 August 2026 at 2:00 PM."
    )


def test_mixed_no_with_bare_number_word_is_not_swallowed_by_fastpath():
    text = "No, three."
    action = confirmation_fastpath_action(
        latest_user_text=text,
        has_prepared_booking=False,
        has_prepared_reschedule=True,
        has_prepared_cancel=False,
        is_affirmation=is_explicit_affirmation(text),
        is_rejection=is_explicit_rejection(text),
    )
    assert action is None


def test_spoken_booking_date_omits_current_year_but_keeps_a_different_year():
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from services.voice.tools import VoiceToolset

    timezone = ZoneInfo("Pacific/Auckland")
    toolset = object.__new__(VoiceToolset)
    toolset.tz = timezone
    current_year = datetime.now(timezone).year

    same_year = toolset._display_local_datetime(
        datetime(current_year, 11, 25, 12, 0, tzinfo=timezone).astimezone(UTC)
    )
    assert same_year["spoken_start"] == (
        f"{datetime(current_year, 11, 25).strftime('%A')} 25 November at 12:00 PM"
    )
    assert str(current_year) not in same_year["spoken_start"]

    next_year = toolset._display_local_datetime(
        datetime(current_year + 1, 1, 15, 12, 0, tzinfo=timezone).astimezone(UTC)
    )
    assert next_year["spoken_start"] == (
        f"{datetime(current_year + 1, 1, 15).strftime('%A')} 15 January {current_year + 1} at 12:00 PM"
    )


def test_current_booking_turn_overrides_stale_appointment_management_intent():
    result = decision(
        intent="appointment_management",
        last_tool="find_appointments",
        last_tool_ok=True,
        latest_user_text="How much is a men's cut? I'd like to book one for Friday.",
    )
    assert result.tier is ModelTier.REASONING
    assert result.use_tools is True
    assert result.reason == "consequential_action_request"
    tools = [
        {"type": "function", "function": {"name": name}}
        for name in (
            "get_salon_information",
            "check_availability",
            "book_appointment",
            "find_appointments",
            "reschedule_appointment",
            "cancel_appointment",
            "take_message",
        )
    ]
    selected = select_voice_tool_schemas(
        tools,
        intent="appointment_management",
        routing_reason=result.reason,
        latest_user_text="How much is a men's cut? I'd like to book one for Friday.",
    )
    selected_names = {tool["function"]["name"] for tool in selected}
    assert {"book_appointment", "check_availability"} <= selected_names
    assert "reschedule_appointment" not in selected_names
    assert "cancel_appointment" not in selected_names


def test_generic_appointment_request_overrides_stale_enquiry_intent():
    result = decision(intent="enquiry", latest_user_text="Can I get an appointment?")
    assert result.tier is ModelTier.REASONING
    assert result.use_tools is True
    assert result.reason == "consequential_action_request"
    tools = [
        {"type": "function", "function": {"name": name}}
        for name in (
            "get_salon_information",
            "check_availability",
            "book_appointment",
            "find_appointments",
            "reschedule_appointment",
            "cancel_appointment",
            "take_message",
        )
    ]
    selected = select_voice_tool_schemas(
        tools,
        intent="enquiry",
        routing_reason=result.reason,
        latest_user_text="Can I get an appointment?",
    )
    names = {tool["function"]["name"] for tool in selected}
    assert names == {
        "get_salon_information",
        "check_availability",
        "book_appointment",
        "take_message",
    }


def test_generic_appointment_request_variants_are_recognised():
    for phrase in (
        "Can I get an appointment?",
        "Could I have an appointment, please?",
        "I'd like to make an appointment.",
        "I need to get an appointment.",
    ):
        assert decision(intent="enquiry", latest_user_text=phrase).reason == (
            "consequential_action_request"
        )


def test_appointment_information_question_remains_an_enquiry():
    result = decision(intent="enquiry", latest_user_text="What appointments do you offer?")
    assert result.reason == "salon_enquiry"
