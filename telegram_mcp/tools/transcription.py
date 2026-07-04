"""Telegram API transcription MCP tools."""

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Optional, Union

from telethon import errors as _errors
from telethon import events as _events
from telethon import functions, types, utils

from telegram_mcp.runtime import (
    ToolAnnotations,
    clients,
    get_client,
    is_multi_mode,
    json_serializer,
    log_and_format_error,
    logger,
    mcp,
    resolve_entity,
    sanitize_user_content,
    validate_id,
)


COMPLETED_CACHE_TTL = 60 * 60
PENDING_CACHE_TTL = 5 * 60


@dataclass
class _CachedTranscription:
    payload: dict
    expires_at: float


_pending_by_key: dict[tuple[str, str, int, str], asyncio.Future] = {}
_cache_by_message: dict[tuple[str, str, int], _CachedTranscription] = {}
_registered_client_ids: set[int] = set()


def _json(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, default=json_serializer)


def _trial_payload(result) -> Optional[dict]:
    remains_num = getattr(result, "trial_remains_num", None)
    remains_until_date = getattr(result, "trial_remains_until_date", None)
    if remains_num is None and remains_until_date is None:
        return None
    return {
        "remains_num": remains_num,
        "remains_until_date": (
            str(remains_until_date) if remains_until_date is not None else None
        ),
    }


def _media_kind(msg) -> Optional[str]:
    if getattr(msg, "voice", None) is not None:
        return "voice"
    if getattr(msg, "video_note", None) is not None:
        return "video_note"
    return None


def _observed_media_kind(msg) -> Optional[str]:
    for name in ("voice", "video_note", "video", "audio", "document"):
        if getattr(msg, name, None) is not None:
            return name
    if getattr(msg, "media", None) is not None:
        return "media"
    return None


def _peer_key(value) -> str:
    try:
        return str(utils.get_peer_id(value))
    except Exception:
        pass

    for attr in ("channel_id", "chat_id", "user_id", "id"):
        attr_value = getattr(value, attr, None)
        if attr_value is not None:
            return str(attr_value)

    return str(value)


def _account_label(account: Optional[str]) -> str:
    if account is None:
        if len(clients) == 1:
            return next(iter(clients.keys()))
        return "default"
    return account.lower()


def _prune_cache() -> None:
    now = time.time()
    for key, cached in list(_cache_by_message.items()):
        if cached.expires_at <= now:
            _cache_by_message.pop(key, None)


def _cache_payload(key: tuple[str, str, int], payload: dict, ttl: int) -> None:
    _cache_by_message[key] = _CachedTranscription(
        payload=dict(payload),
        expires_at=time.time() + ttl,
    )


def _completed_payload(
    *,
    media_kind: str,
    chat_id: Union[int, str],
    message_id: int,
    transcription_id,
    text: str,
    trial: Optional[dict] = None,
) -> dict:
    return {
        "status": "completed",
        "source": "telegram",
        "media_kind": media_kind,
        "chat_id": chat_id,
        "message_id": message_id,
        "transcription_id": str(transcription_id),
        "text": sanitize_user_content(text or ""),
        "trial": trial,
    }


def _pending_payload(
    *,
    media_kind: str,
    chat_id: Union[int, str],
    message_id: int,
    transcription_id,
    text: str = "",
    trial: Optional[dict] = None,
) -> dict:
    return {
        "status": "pending",
        "source": "telegram",
        "media_kind": media_kind,
        "chat_id": chat_id,
        "message_id": message_id,
        "transcription_id": str(transcription_id),
        "text": sanitize_user_content(text or ""),
        "trial": trial,
        "retry_hint": "call transcribe_media_message again later",
    }


def _error_payload(error: str, message: str, **extra) -> dict:
    payload = {
        "status": "error",
        "source": "telegram",
        "error": error,
        "message": message,
    }
    payload.update(extra)
    return payload


def _map_transcription_error(error: Exception) -> dict:
    if isinstance(error, _errors.PremiumAccountRequiredError):
        return _error_payload(
            "premium_required",
            "Telegram requires Premium or available quota.",
        )
    if isinstance(error, _errors.MsgIdInvalidError):
        return _error_payload(
            "invalid_message_id",
            "Telegram rejected this message ID.",
        )
    if isinstance(error, _errors.PeerIdInvalidError):
        return _error_payload("invalid_peer", "Telegram rejected this chat peer.")

    raw_message = getattr(error, "message", None) or str(error)
    normalized = str(raw_message).upper()
    if "PREMIUM_ACCOUNT_REQUIRED" in normalized:
        return _error_payload(
            "premium_required",
            "Telegram requires Premium or available quota.",
        )
    if "MSG_VOICE_TOO_LONG" in normalized:
        return _error_payload(
            "voice_too_long",
            "Telegram cannot transcribe this message because it is too long.",
        )
    if "MSG_VOICE_MISSING" in normalized:
        return _error_payload(
            "unsupported_media_type",
            "Telegram did not find a transcribable voice or video note.",
        )
    if "TRANSCRIPTION_FAILED" in normalized:
        return _error_payload(
            "transcription_failed",
            "Telegram failed to transcribe this message.",
        )
    if "MSG_ID_INVALID" in normalized:
        return _error_payload(
            "invalid_message_id",
            "Telegram rejected this message ID.",
        )
    if "PEER_ID_INVALID" in normalized:
        return _error_payload("invalid_peer", "Telegram rejected this chat peer.")

    return _error_payload(
        "telegram_rpc_error",
        "Telegram returned an unexpected transcription error.",
    )


async def _on_transcription_update(account_label: str, event) -> None:
    update = getattr(event, "original_update", event)
    if not isinstance(update, types.UpdateTranscribedAudio):
        return

    peer_id = _peer_key(getattr(update, "peer", None))
    message_id = getattr(update, "msg_id", None)
    transcription_id = str(getattr(update, "transcription_id", ""))
    if message_id is None or not transcription_id:
        return

    message_key = (account_label, peer_id, int(message_id))
    payload = {
        "status": "pending" if getattr(update, "pending", False) else "completed",
        "source": "telegram",
        "chat_id": peer_id,
        "message_id": int(message_id),
        "transcription_id": transcription_id,
        "text": sanitize_user_content(getattr(update, "text", "") or ""),
    }
    ttl = PENDING_CACHE_TTL if payload["status"] == "pending" else COMPLETED_CACHE_TTL
    _cache_payload(message_key, payload, ttl)

    pending_key = (account_label, peer_id, int(message_id), transcription_id)
    future = _pending_by_key.get(pending_key)
    if future is not None and not future.done() and payload["status"] == "completed":
        future.set_result(payload)


def _register_transcription_handlers() -> None:
    for label, client in clients.items():
        client_id = id(client)
        if client_id in _registered_client_ids:
            continue
        try:
            client.add_event_handler(
                lambda event, account_label=label: _on_transcription_update(
                    account_label,
                    event,
                ),
                _events.Raw,
            )
            _registered_client_ids.add(client_id)
        except Exception:
            logger.exception("failed to register transcription update handler")


async def _get_transcribable_message(cl, entity, chat_id, message_id):
    msg = await cl.get_messages(entity, ids=message_id)
    if msg is None:
        return (
            None,
            None,
            _error_payload(
                "message_not_found",
                "No message was found for the provided message_id.",
                chat_id=chat_id,
                message_id=message_id,
            ),
        )

    media_kind = _media_kind(msg)
    if media_kind is None:
        return (
            None,
            None,
            _error_payload(
                "unsupported_media_type",
                "Only Telegram voice messages and video notes are supported.",
                chat_id=chat_id,
                message_id=message_id,
                media_kind=_observed_media_kind(msg),
            ),
        )

    return msg, media_kind, None


async def _request_transcription(cl, entity, message_id):
    input_peer = await cl.get_input_entity(entity)
    try:
        return (
            await cl(
                functions.messages.TranscribeAudioRequest(
                    peer=input_peer,
                    msg_id=message_id,
                )
            ),
            None,
        )
    except Exception as exc:
        return None, _map_transcription_error(exc)


async def _wait_for_completed_payload(
    *,
    label: str,
    peer_id: str,
    message_id: int,
    transcription_id: str,
    wait_seconds: float,
    pending_payload: dict,
):
    if wait_seconds <= 0:
        return pending_payload

    loop = asyncio.get_running_loop()
    future = loop.create_future()
    pending_key = (label, peer_id, int(message_id), transcription_id)
    _pending_by_key[pending_key] = future
    try:
        return await asyncio.wait_for(future, timeout=wait_seconds)
    except asyncio.TimeoutError:
        return pending_payload
    finally:
        if _pending_by_key.get(pending_key) is future:
            _pending_by_key.pop(pending_key, None)


@mcp.tool(
    annotations=ToolAnnotations(
        title="Transcribe Media Message",
        openWorldHint=True,
        readOnlyHint=True,
    )
)
@validate_id("chat_id")
async def transcribe_media_message(
    chat_id: Union[int, str],
    message_id: int,
    wait_seconds: float = 30.0,
    account: str = None,
) -> str:
    """
    Transcribe a Telegram voice message or video note using Telegram's own API.

    Use this after locating a message with media=voice or media=video_note via
    get_messages. The tool does not download media. It returns JSON with
    status=completed, status=pending for retryable Telegram jobs, or
    status=error for unsupported media and Telegram RPC errors.
    """
    try:
        _register_transcription_handlers()
        _prune_cache()

        if is_multi_mode() and account is None:
            return _json(
                _error_payload(
                    "account_required",
                    "The account parameter is required in multi-account mode.",
                    available_accounts=sorted(clients.keys()),
                )
            )

        wait_seconds = max(0.0, float(wait_seconds))
        cl = get_client(account)
        label = _account_label(account)
        entity = await resolve_entity(chat_id, cl)
        peer_id = _peer_key(entity)
        message_key = (label, peer_id, int(message_id))

        cached = _cache_by_message.get(message_key)
        if cached is not None and cached.expires_at > time.time():
            return _json(cached.payload)

        _, media_kind, message_error = await _get_transcribable_message(
            cl,
            entity,
            chat_id,
            message_id,
        )
        if message_error is not None:
            return _json(message_error)

        result, request_error = await _request_transcription(cl, entity, message_id)
        if request_error is not None:
            return _json(request_error)

        transcription_id = str(getattr(result, "transcription_id", ""))
        trial = _trial_payload(result)
        if not getattr(result, "pending", False):
            payload = _completed_payload(
                media_kind=media_kind,
                chat_id=chat_id,
                message_id=message_id,
                transcription_id=transcription_id,
                text=getattr(result, "text", "") or "",
                trial=trial,
            )
            _cache_payload(message_key, payload, COMPLETED_CACHE_TTL)
            return _json(payload)

        pending_payload = _pending_payload(
            media_kind=media_kind,
            chat_id=chat_id,
            message_id=message_id,
            transcription_id=transcription_id,
            text=getattr(result, "text", "") or "",
            trial=trial,
        )
        _cache_payload(message_key, pending_payload, PENDING_CACHE_TTL)
        completed = await _wait_for_completed_payload(
            label=label,
            peer_id=peer_id,
            message_id=message_id,
            transcription_id=transcription_id,
            wait_seconds=wait_seconds,
            pending_payload=pending_payload,
        )
        if completed is pending_payload:
            return _json(pending_payload)

        completed.setdefault("media_kind", media_kind)
        completed["chat_id"] = chat_id
        completed["trial"] = completed.get("trial")
        _cache_payload(message_key, completed, COMPLETED_CACHE_TTL)
        return _json(completed)
    except Exception as exc:
        return log_and_format_error(
            "transcribe_media_message",
            exc,
            chat_id=chat_id,
            message_id=message_id,
        )


_register_transcription_handlers()


__all__ = [
    "transcribe_media_message",
]
