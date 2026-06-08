"""Phase 13: Telegram listener — parsing, allowlist, replies (API mocked)."""

from __future__ import annotations

from selecta.db import Database, QueueStatus, SourceChannel
from selecta.telegram import (
    TelegramMessage,
    handle_message,
    parse_allowlist,
    run_listener,
)


class FakeClient:
    """A fake Telegram API: serves preset update batches, records replies."""

    def __init__(self, batches: list[list[TelegramMessage]]) -> None:
        self._batches = list(batches)
        self.sent: list[tuple[int, str]] = []

    def get_updates(self, *, offset: int | None, timeout: int) -> list[TelegramMessage]:
        return self._batches.pop(0) if self._batches else []

    def send_message(self, chat_id: int, text: str) -> None:
        self.sent.append((chat_id, text))

    def exhausted(self) -> bool:
        return not self._batches


# --------------------------------------------------------------------------- #
# allowlist parsing
# --------------------------------------------------------------------------- #


def test_parse_allowlist() -> None:
    assert parse_allowlist("123, 456") == {123, 456}
    assert parse_allowlist("") == set()
    assert parse_allowlist(None) == set()
    assert parse_allowlist("123, notanint, 789") == {123, 789}


# --------------------------------------------------------------------------- #
# handle_message
# --------------------------------------------------------------------------- #


def test_handle_message_enqueues_and_acks() -> None:
    db = Database.open(":memory:")
    reply = handle_message(db, TelegramMessage(update_id=1, chat_id=7, text="Bicep - Glue"))
    assert reply is not None and "Queued" in reply
    pending = db.queue_by_status(QueueStatus.PENDING)
    assert len(pending) == 1
    assert pending[0].source_channel == SourceChannel.TELEGRAM.value


def test_handle_message_duplicate_reply() -> None:
    db = Database.open(":memory:")
    db.upsert_track(content_hash="h", filepath="/a.flac", artist="Bicep", title="Glue")
    reply = handle_message(db, TelegramMessage(update_id=1, chat_id=7, text="Bicep - Glue"))
    assert reply is not None and "Already" in reply


def test_handle_message_help_on_empty_and_command() -> None:
    db = Database.open(":memory:")
    assert "Send me" in (handle_message(db, TelegramMessage(1, 7, None)) or "")
    assert "queue tracks" in (handle_message(db, TelegramMessage(2, 7, "/start")) or "").lower()


# --------------------------------------------------------------------------- #
# run_listener
# --------------------------------------------------------------------------- #


def test_listener_replies_to_allowlisted_chat() -> None:
    db = Database.open(":memory:")
    client = FakeClient([[TelegramMessage(update_id=10, chat_id=7, text="Four Tet - Baby")]])
    run_listener(db, client, allowed_chats={7}, should_stop=client.exhausted)
    assert len(client.sent) == 1
    assert client.sent[0][0] == 7
    assert len(db.queue_by_status(QueueStatus.PENDING)) == 1


def test_listener_ignores_non_allowlisted_chat() -> None:
    db = Database.open(":memory:")
    client = FakeClient([[TelegramMessage(update_id=10, chat_id=999, text="Sneaky - Track")]])
    run_listener(db, client, allowed_chats={7}, should_stop=client.exhausted)
    assert client.sent == []  # stranger gets no reply
    assert db.queue_by_status(QueueStatus.PENDING) == []  # and nothing queued


def test_listener_empty_allowlist_denies_all() -> None:
    # An empty allowlist must be deny-all, never allow-all.
    db = Database.open(":memory:")
    client = FakeClient([[TelegramMessage(update_id=10, chat_id=7, text="Anyone - Track")]])
    run_listener(db, client, allowed_chats=set(), should_stop=client.exhausted)
    assert client.sent == []
    assert db.queue_by_status(QueueStatus.PENDING) == []


def test_listener_advances_offset_past_messages() -> None:
    db = Database.open(":memory:")
    seen_offsets: list[int | None] = []

    class RecordingClient(FakeClient):
        def get_updates(self, *, offset: int | None, timeout: int):
            seen_offsets.append(offset)
            return super().get_updates(offset=offset, timeout=timeout)

    client = RecordingClient([
        [TelegramMessage(update_id=10, chat_id=7, text="A - B")],
        [TelegramMessage(update_id=11, chat_id=7, text="C - D")],
    ])
    run_listener(db, client, allowed_chats={7}, should_stop=client.exhausted)
    # Second poll must request offset = previous update_id + 1.
    assert seen_offsets[1] == 11
