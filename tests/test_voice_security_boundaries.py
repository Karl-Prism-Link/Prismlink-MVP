from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from core.config import Settings


def _request(host: str = "127.0.0.1") -> Request:
    return Request({"type": "http", "headers": [], "client": (host, 12345)})


@pytest.mark.asyncio
async def test_aurora_callback_fails_closed_when_token_is_unset(monkeypatch):
    from apps.api.routes import aurora

    monkeypatch.setattr(aurora, "settings", Settings(_env_file=None, aurora_event_token=None))
    event = aurora.AuroraEvent(event="trunk.registered", call_id="system")

    with pytest.raises(HTTPException) as exc:
        await aurora.receive_aurora_event(event, _request(), authorization=None)

    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_aurora_callback_requires_valid_bearer_token(monkeypatch):
    from apps.api.routes import aurora

    token = "a" * 48
    monkeypatch.setattr(aurora, "settings", Settings(_env_file=None, aurora_event_token=token))
    event = aurora.AuroraEvent(event="trunk.registered", call_id="system")

    with pytest.raises(HTTPException) as exc:
        await aurora.receive_aurora_event(event, _request(), authorization="Bearer wrong")

    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_aurora_callback_rejects_unknown_event_names(monkeypatch):
    from apps.api.routes import aurora

    token = "a" * 48
    monkeypatch.setattr(aurora, "settings", Settings(_env_file=None, aurora_event_token=token))
    event = aurora.AuroraEvent(event="call.injected", call_id="00000000-0000-0000-0000-000000000001")

    with pytest.raises(HTTPException) as exc:
        await aurora.receive_aurora_event(event, _request(), authorization=f"Bearer {token}")

    assert exc.value.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("called_number", [None, "unknown-did"])
async def test_telephony_call_never_falls_back_to_default_tenant(monkeypatch, called_number):
    from apps.voice import bot

    class FakeDB:
        closed = False

        async def close(self):
            self.closed = True

    db = FakeDB()

    class FakeTenantRepository:
        def __init__(self, _db):
            pass

        async def by_phone_number(self, number):
            assert number == called_number
            return None

    monkeypatch.setattr(bot, "DBSession", lambda: db)
    monkeypatch.setattr(bot, "TenantRepository", FakeTenantRepository)
    monkeypatch.setattr(
        bot,
        "settings",
        Settings(
            _env_file=None,
            deepgram_api_key="test-deepgram-key",
            voice_tenant_slug="default-salon",
        ),
    )

    with pytest.raises(RuntimeError, match="Inbound telephony"):
        await bot.run_bot(
            None,
            None,
            external_call_id="aurora_00000000-0000-0000-0000-000000000001",
            called_number=called_number,
        )

    assert db.closed
