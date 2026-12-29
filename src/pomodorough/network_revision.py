from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, QUrl
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest

from . import __version__

MAX_SSE_BUFFER_BYTES = 64 * 1024
MAX_SSE_LINE_BYTES = 64 * 1024
MAX_SSE_EVENT_BYTES = 64 * 1024


class RevisionEventOverflowError(Exception):
    """Raised when an SSE stream exceeds its bounded buffer."""


@dataclass(frozen=True)
class EventLogHeadHint:
    log_epoch: int
    head_seq: int


class RevisionEventParser:
    def __init__(
        self,
        max_buffer_bytes: int = MAX_SSE_BUFFER_BYTES,
        max_line_bytes: int = MAX_SSE_LINE_BYTES,
        max_event_bytes: int = MAX_SSE_EVENT_BYTES,
        event_mode: str = "v1",
    ) -> None:
        self.buffer = b""
        self.data_lines: list[bytes] = []
        self.event_name: bytes = b""
        self.event_mode = event_mode
        self.max_buffer_bytes = max_buffer_bytes
        self.max_line_bytes = max_line_bytes
        self.max_event_bytes = max_event_bytes
        self._event_bytes = 0

    def _discard(self) -> None:
        self.buffer = b""
        self.data_lines = []
        self.event_name = b""
        self._event_bytes = 0

    def feed(self, chunk: bytes) -> list[Any]:
        self.buffer += chunk
        if len(self.buffer) > self.max_buffer_bytes:
            self._discard()
            raise RevisionEventOverflowError("SSE buffer exceeds size limit.")
        revisions: list[Any] = []
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            if len(line) > self.max_line_bytes:
                self._discard()
                raise RevisionEventOverflowError("SSE line exceeds size limit.")
            line = line.rstrip(b"\r")
            if not line:
                revision = self._dispatch()
                if revision is not None:
                    revisions.append(revision)
            elif line.startswith(b"event:"):
                name = line[6:]
                self.event_name = name[1:] if name.startswith(b" ") else name
            elif line.startswith(b"data:"):
                data = line[5:]
                if data.startswith(b" "):
                    data = data[1:]
                self._event_bytes += len(data)
                if self._event_bytes > self.max_event_bytes:
                    self._discard()
                    raise RevisionEventOverflowError("SSE event exceeds size limit.")
                self.data_lines.append(data)
        return revisions

    def _dispatch(self) -> Any:
        if not self.data_lines:
            self.event_name = b""
            return None
        raw = b"\n".join(self.data_lines)
        event_name = self.event_name
        self.data_lines = []
        self.event_name = b""
        self._event_bytes = 0
        if self.event_mode == "v2":
            return self._parse_v2_head(raw, event_name)
        try:
            document = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            try:
                document = raw.decode()
            except UnicodeDecodeError:
                return None
        value = document.get("revision") if isinstance(document, dict) else document
        if isinstance(value, bool):
            return None
        try:
            revision = int(value)
        except (TypeError, ValueError):
            return None
        return revision if revision >= 0 else None

    @staticmethod
    def _parse_v2_head(raw: bytes, event_name: bytes) -> EventLogHeadHint | None:
        if event_name and event_name != b"head":
            return None
        try:
            document = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(document, dict):
            return None
        log_epoch = document.get("logEpoch")
        head_seq = document.get("headSeq")
        if (
            type(log_epoch) is not int
            or type(head_seq) is not int
            or log_epoch < 1
            or head_seq < 0
        ):
            return None
        return EventLogHeadHint(log_epoch=log_epoch, head_seq=head_seq)


@dataclass
class RevisionStreamState:
    reply: QNetworkReply | None = None
    parser: RevisionEventParser = field(default_factory=RevisionEventParser)
    reconnect_attempt: int = 0
    connected: bool = False


@dataclass(frozen=True)
class RevisionFinish:
    was_active: bool
    status: Any = None
    revisions: tuple[Any, ...] = ()


class RevisionStream:
    def __init__(
        self,
        parent: QObject,
        api_base: str,
        reconnect: Callable[[], None],
        randbelow: Callable[[int], int],
        valid_response: Callable[[QNetworkReply], bool] | None = None,
    ) -> None:
        self.api_base = api_base
        self.state = RevisionStreamState()
        self.network: Any = QNetworkAccessManager(parent)
        self.reconnect_timer = QTimer(parent)
        self.reconnect_timer.setSingleShot(True)
        self.reconnect_timer.timeout.connect(reconnect)
        self.randbelow = randbelow
        self.response_is_valid = valid_response or self.valid_response
        self._state_changed: Callable[[bool], None] | None = None
        self.protocol_version: int = 1

    def _set_connected(self, connected: bool) -> None:
        if self.state.connected == connected:
            return
        self.state.connected = connected
        if self._state_changed is not None:
            self._state_changed(connected)

    def start(
        self,
        access_token: str,
        ready_read: Callable[[QNetworkReply], None],
        finished: Callable[[QNetworkReply], None],
        state_changed: Callable[[bool], None] | None = None,
    ) -> None:
        self.reconnect_timer.stop()
        self._state_changed = state_changed
        self._set_connected(False)
        stream_path = "/api/v2/stream" if self.protocol_version == 2 else "/api/v1/stream"
        request = QNetworkRequest(QUrl(f"{self.api_base}{stream_path}"))
        request.setRawHeader(b"Accept", b"text/event-stream")
        request.setRawHeader(
            b"User-Agent", f"Pomodorough-Desktop/{__version__}".encode("ascii")
        )
        request.setRawHeader(b"Authorization", f"Bearer {access_token}".encode())
        reply = self.network.get(request)
        self.state.reply = reply
        self.state.parser = RevisionEventParser(
            event_mode="v2" if self.protocol_version == 2 else "v1"
        )
        meta_changed = getattr(reply, "metaDataChanged", None)
        if meta_changed is not None:
            meta_changed.connect(
                lambda reply=reply: self._on_metadata_changed(reply)
            )
        reply.readyRead.connect(lambda reply=reply: ready_read(reply))
        reply.finished.connect(lambda reply=reply: finished(reply))

    def _on_metadata_changed(self, reply: QNetworkReply) -> None:
        if reply is self.state.reply and self.response_is_valid(reply):
            self._set_connected(True)

    def read(self, reply: QNetworkReply) -> tuple[int, ...]:
        if reply is not self.state.reply:
            return ()
        if not self.response_is_valid(reply):
            reply.readAll()
            return ()
        self._set_connected(True)
        try:
            revisions = tuple(self.state.parser.feed(bytes(reply.readAll())))
        except RevisionEventOverflowError:
            self._drop_overflowed_stream(reply)
            return ()
        if revisions:
            self.state.reconnect_attempt = 0
        return revisions

    @staticmethod
    def valid_response(reply: QNetworkReply) -> bool:
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        content_type = bytes(reply.rawHeader("Content-Type"))
        media_type = content_type.split(b";", 1)[0].strip().lower()
        return status == 200 and media_type == b"text/event-stream"

    def _drop_overflowed_stream(self, reply: QNetworkReply) -> None:
        parser = self.state.parser
        self.state.parser = RevisionEventParser(
            parser.max_buffer_bytes,
            parser.max_line_bytes,
            parser.max_event_bytes,
            event_mode=parser.event_mode,
        )
        reply.abort()

    def finish(self, reply: QNetworkReply) -> RevisionFinish:
        if reply is not self.state.reply:
            reply.deleteLater()
            return RevisionFinish(False)
        revisions = self.read(reply)
        status = reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        self.state.reply = None
        self._set_connected(False)
        reply.deleteLater()
        return RevisionFinish(True, status, revisions)

    def schedule_reconnect(self) -> None:
        exponent = min(self.state.reconnect_attempt, 5)
        base_ms = min(20_000, 1_000 * (2**exponent))
        jitter_ms = self.randbelow(min(10_000, base_ms // 2) + 1)
        self.state.reconnect_attempt += 1
        self.reconnect_timer.start(min(30_000, base_ms + jitter_ms))

    def stop(self) -> None:
        self.reconnect_timer.stop()
        self.state.reconnect_attempt = 0
        reply = self.state.reply
        self.state.reply = None
        self._set_connected(False)
        self.state.parser = RevisionEventParser()
        if reply is not None:
            reply.abort()
            reply.deleteLater()
