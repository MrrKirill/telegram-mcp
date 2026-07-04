import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from telegram_mcp.tools import messages


class _FakeClient:
    async def get_messages(self, entity, limit=20, **params):
        return [
            SimpleNamespace(
                id=51540,
                sender=SimpleNamespace(first_name="Kirill"),
                sender_id=1228362616,
                date=datetime(2026, 7, 4, 18, 26, 59, tzinfo=timezone.utc),
                message="plain text",
                voice=None,
                video_note=None,
                video=None,
                audio=None,
                gif=None,
                document=None,
                photo=None,
                sticker=None,
                contact=None,
                geo=None,
                poll=None,
                media=None,
                web_preview=None,
                grouped_id=None,
                reply_to=None,
                replies=None,
                reactions=None,
                views=None,
                forwards=None,
            ),
            SimpleNamespace(
                id=51541,
                sender=SimpleNamespace(first_name="Kirill"),
                sender_id=1228362616,
                date=datetime(2026, 7, 4, 18, 27, 58, tzinfo=timezone.utc),
                message="",
                voice=object(),
                video_note=None,
                video=None,
                audio=None,
                gif=None,
                document=None,
                photo=None,
                sticker=None,
                contact=None,
                geo=None,
                poll=None,
                media=object(),
                web_preview=None,
                grouped_id=None,
                reply_to=None,
                replies=None,
                reactions=None,
                views=None,
                forwards=None,
            ),
        ]


@pytest.mark.asyncio
async def test_list_messages_includes_media_label(monkeypatch):
    client = _FakeClient()
    monkeypatch.setattr(messages, "get_client", lambda account=None: client)

    async def _resolve_entity(chat_id, cl):
        assert chat_id == 42
        assert cl is client
        return "entity:42"

    monkeypatch.setattr(messages, "resolve_entity", _resolve_entity)

    raw = await messages.list_messages(42, limit=1)

    payload = json.loads(raw)
    assert payload["results"][0]["id"] == 51540
    assert payload["results"][0]["text"] == "plain text"
    assert payload["results"][0]["media"] is None
    assert payload["results"][1]["id"] == 51541
    assert payload["results"][1]["text"] == "[empty]"
    assert payload["results"][1]["media"] == "voice"
