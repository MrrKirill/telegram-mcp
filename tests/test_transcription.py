import asyncio
import json
from types import SimpleNamespace

import pytest
from telethon import errors, types

from telegram_mcp.tools import transcription


class _FakeTranscribedAudio:
    def __init__(
        self,
        *,
        pending=False,
        transcription_id=123456789,
        text="transcribed text",
        trial_remains_num=None,
        trial_remains_until_date=None,
    ):
        self.pending = pending
        self.transcription_id = transcription_id
        self.text = text
        self.trial_remains_num = trial_remains_num
        self.trial_remains_until_date = trial_remains_until_date


class _FakeClient:
    def __init__(self, *, message, result=None, error=None):
        self.message = message
        self.result = result or _FakeTranscribedAudio()
        self.error = error
        self.requests = []

    async def get_messages(self, entity, ids):
        self.seen_entity = entity
        self.seen_message_id = ids
        return self.message

    async def get_input_entity(self, entity):
        return f"input:{entity}"

    async def __call__(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.result


def _message(**attrs):
    base = {
        "id": 101,
        "voice": None,
        "video_note": None,
        "video": None,
        "audio": None,
        "document": None,
    }
    base.update(attrs)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _reset_transcription_state(monkeypatch):
    transcription._pending_by_key.clear()
    transcription._cache_by_message.clear()
    monkeypatch.setattr(transcription, "clients", {"default": object()})
    monkeypatch.setattr(transcription, "is_multi_mode", lambda: False)

    async def _resolve_entity(chat_id, cl):
        return SimpleNamespace(id=chat_id)

    monkeypatch.setattr(transcription, "resolve_entity", _resolve_entity)
    monkeypatch.setattr(transcription, "_register_transcription_handlers", lambda: None)


@pytest.mark.asyncio
async def test_transcribes_voice_message_immediately(monkeypatch):
    client = _FakeClient(
        message=_message(voice=object()),
        result=_FakeTranscribedAudio(
            pending=False,
            transcription_id=777,
            text="voice transcript",
            trial_remains_num=1,
            trial_remains_until_date=1893456000,
        ),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message(42, 101)

    payload = json.loads(raw)
    assert payload["status"] == "completed"
    assert payload["source"] == "telegram"
    assert payload["media_kind"] == "voice"
    assert payload["chat_id"] == 42
    assert payload["message_id"] == 101
    assert payload["transcription_id"] == "777"
    assert payload["text"] == "voice transcript"
    assert payload["trial"] == {
        "remains_num": 1,
        "remains_until_date": "1893456000",
    }
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_transcribes_video_note_message_immediately(monkeypatch):
    client = _FakeClient(
        message=_message(video_note=object()),
        result=_FakeTranscribedAudio(
            pending=False,
            transcription_id=888,
            text="video note transcript",
        ),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message("some_chat", 101)

    payload = json.loads(raw)
    assert payload["status"] == "completed"
    assert payload["media_kind"] == "video_note"
    assert payload["text"] == "video note transcript"


@pytest.mark.asyncio
async def test_waits_for_final_update_when_transcription_is_pending(monkeypatch):
    client = _FakeClient(
        message=_message(voice=object()),
        result=_FakeTranscribedAudio(pending=True, transcription_id=999, text=""),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    async def _send_update():
        await asyncio.sleep(0)
        update = types.UpdateTranscribedAudio(
            peer=types.PeerUser(42),
            msg_id=101,
            transcription_id=999,
            text="finished after update",
            pending=False,
        )
        await transcription._on_transcription_update("default", update)

    update_task = asyncio.create_task(_send_update())
    raw = await transcription.transcribe_media_message(42, 101, wait_seconds=1)
    await update_task

    payload = json.loads(raw)
    assert payload["status"] == "completed"
    assert payload["text"] == "finished after update"
    assert payload["transcription_id"] == "999"


@pytest.mark.asyncio
async def test_returns_pending_when_update_does_not_arrive_before_timeout(monkeypatch):
    client = _FakeClient(
        message=_message(voice=object()),
        result=_FakeTranscribedAudio(pending=True, transcription_id=999, text=""),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message(42, 101, wait_seconds=0.01)

    payload = json.loads(raw)
    assert payload["status"] == "pending"
    assert payload["transcription_id"] == "999"
    assert payload["retry_hint"] == "call transcribe_media_message again later"


@pytest.mark.asyncio
async def test_late_update_is_cached_for_retry(monkeypatch):
    client = _FakeClient(
        message=_message(voice=object()),
        result=_FakeTranscribedAudio(pending=True, transcription_id=999, text=""),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    first = await transcription.transcribe_media_message(42, 101, wait_seconds=0.01)
    assert json.loads(first)["status"] == "pending"

    update = types.UpdateTranscribedAudio(
        peer=types.PeerUser(42),
        msg_id=101,
        transcription_id=999,
        text="late transcript",
        pending=False,
    )
    await transcription._on_transcription_update("default", update)

    second = await transcription.transcribe_media_message(42, 101, wait_seconds=0.01)

    payload = json.loads(second)
    assert payload["status"] == "completed"
    assert payload["text"] == "late transcript"
    assert len(client.requests) == 1


@pytest.mark.asyncio
async def test_returns_error_when_message_is_not_found(monkeypatch):
    client = _FakeClient(message=None)
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message(42, 101)

    payload = json.loads(raw)
    assert payload["status"] == "error"
    assert payload["error"] == "message_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("media_kind", ["video", "audio", "document"])
async def test_non_transcribable_media_types_are_not_supported_in_v1(
    monkeypatch,
    media_kind,
):
    client = _FakeClient(message=_message(**{media_kind: object()}))
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message(42, 101)

    payload = json.loads(raw)
    assert payload["status"] == "error"
    assert payload["error"] == "unsupported_media_type"
    assert payload["media_kind"] == media_kind
    assert client.requests == []


@pytest.mark.asyncio
async def test_multi_account_requires_explicit_account(monkeypatch):
    monkeypatch.setattr(transcription, "is_multi_mode", lambda: True)
    monkeypatch.setattr(
        transcription,
        "clients",
        {"work": object(), "personal": object()},
    )

    raw = await transcription.transcribe_media_message(42, 101)

    payload = json.loads(raw)
    assert payload["status"] == "error"
    assert payload["error"] == "account_required"
    assert payload["available_accounts"] == ["personal", "work"]


@pytest.mark.asyncio
async def test_maps_premium_required_error(monkeypatch):
    client = _FakeClient(
        message=_message(voice=object()),
        error=errors.PremiumAccountRequiredError(request=None),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message(42, 101)

    payload = json.loads(raw)
    assert payload["status"] == "error"
    assert payload["error"] == "premium_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("MSG_VOICE_TOO_LONG", "voice_too_long"),
        ("TRANSCRIPTION_FAILED", "transcription_failed"),
        ("MSG_VOICE_MISSING", "unsupported_media_type"),
    ],
)
async def test_maps_documented_rpc_error_messages(monkeypatch, message, expected):
    class _RpcLikeError(Exception):
        def __init__(self, rpc_message):
            super().__init__(rpc_message)
            self.message = rpc_message

    client = _FakeClient(
        message=_message(voice=object()),
        error=_RpcLikeError(message),
    )
    monkeypatch.setattr(transcription, "get_client", lambda account=None: client)

    raw = await transcription.transcribe_media_message(42, 101)

    payload = json.loads(raw)
    assert payload["status"] == "error"
    assert payload["error"] == expected
