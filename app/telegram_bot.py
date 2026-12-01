"""Telegram long polling and session composition for the AP assistant."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections.abc import Callable, MutableMapping
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from time import monotonic, sleep
from typing import Any, Protocol, overload
from urllib import request
from urllib.error import HTTPError
from urllib.parse import quote

from app.adapters.mcp_client import InboxAttachmentStore, McpToolProvider, build_stdio_params
from app.agent.assistant import AssistantSession, AttachmentStore, Reply, ToolEvent, ToolProvider
from app.agent.orchestrator import LLMClient
from app.agent.prompts import ASSISTANT_FAILSAFE_REPLY
from app.application import MAX_DOCUMENT_BYTES
from app.cli import BackendUnavailable, build_chat_llm, format_money, reply_lines

logger = logging.getLogger(__name__)

API_ORIGIN = "https://api.telegram.org"
SESSION_TTL = 30 * 60
MAX_INPUT_CHARS = 4000
MAX_REPLY_CHARS = 4096
CONFIRM_COMMAND = re.compile(r"/confirm(?:_| INV-)(\d{3})")
HELP = (
    "Send a message or attach a PDF of up to 5 MB. "
    "Use /balance for cash balances or /reset to start a new conversation. "
    "Use /confirm_NNN or /confirm INV-NNN to confirm a pending payment proposal."
)
PDF_ONLY = "Attachments: only PDF up to 5 MB."
TEXT_LIMIT = "Messages and captions must be at most 4,000 characters."

type JsonObject = dict[str, Any]


class TelegramTransport(Protocol):
    @overload
    def __call__(self, method: str, payload: JsonObject, /) -> JsonObject: ...

    @overload
    def __call__(self, file_path: str, /) -> bytes: ...


class TelegramError(Exception):
    def __init__(self, code: int, description: str) -> None:
        super().__init__(description)
        self.code = code
        self.description = description


def _telegram_request(action: Callable[[], object]) -> object:
    # Raise outside the handler so a transport exception carrying the URL is never chained.
    try:
        return action()
    except HTTPError as exc:
        code = exc.code
        with suppress(Exception):
            exc.close()
        error = TelegramError(code, "Telegram HTTP request failed")
    except Exception:
        error = TelegramError(0, "Telegram transport failed")
    raise error from None


class TelegramApi:
    def __init__(self, token: str, transport: TelegramTransport | None = None) -> None:
        self._token = token
        self._url_token = quote(token, safe=":")
        self._transport = transport

    def _call(self, method: str, payload: JsonObject, *, http_timeout: int = 30) -> Any:
        def invoke() -> object:
            if self._transport is not None:
                return self._transport(method, payload)
            req = request.Request(  # noqa: S310 - fixed HTTPS origin
                f"{API_ORIGIN}/bot{self._url_token}/{method}",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
            )
            with request.urlopen(req, timeout=http_timeout) as response:  # noqa: S310
                return json.loads(response.read())

        envelope = _telegram_request(invoke)
        if not isinstance(envelope, dict):
            raise TelegramError(0, "Invalid Telegram response")
        if envelope.get("ok") is not True:
            code = envelope.get("error_code")
            raise TelegramError(code if type(code) is int else 0, "Telegram API request failed")
        return envelope.get("result")

    def get_updates(self, offset: int, timeout: int = 50) -> list[JsonObject]:
        updates = self._call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message"]},
            http_timeout=timeout + 10,
        )
        if not isinstance(updates, list) or any(
            not isinstance(update, dict) or type(update.get("update_id")) is not int
            for update in updates
        ):
            raise TelegramError(0, "Invalid Telegram updates")
        return updates

    def send_message(self, chat_id: int, text: str) -> None:
        for secret in {self._url_token, self._token}:
            text = text.replace(secret, "[redacted]")
        for start in range(0, len(text), MAX_REPLY_CHARS):
            self._call(
                "sendMessage", {"chat_id": chat_id, "text": text[start : start + MAX_REPLY_CHARS]}
            )

    def send_chat_action(self, chat_id: int, action: str) -> None:
        self._call("sendChatAction", {"chat_id": chat_id, "action": action})

    def get_file(self, file_id: str) -> str:
        result = self._call("getFile", {"file_id": file_id})
        path = result.get("file_path") if isinstance(result, dict) else None
        if not isinstance(path, str) or not path:
            raise TelegramError(0, "Invalid Telegram file response")
        return path

    def download(self, file_path: str) -> bytes:
        if any(part in {"", ".", ".."} for part in file_path.split("/")):
            raise TelegramError(0, "Invalid Telegram file path")

        def invoke() -> object:
            if self._transport is not None:
                return self._transport(file_path)
            path = quote(file_path, safe="/")
            url = f"{API_ORIGIN}/file/bot{self._url_token}/{path}"
            with request.urlopen(url, timeout=30) as response:  # noqa: S310
                return response.read(MAX_DOCUMENT_BYTES + 1)

        body = _telegram_request(invoke)
        if not isinstance(body, bytes):
            raise TelegramError(0, "Invalid Telegram file response")
        return body


@dataclass(slots=True)
class ChatSession:
    assistant: AssistantSession
    last_active: float


class TelegramBot:
    def __init__(
        self,
        api: TelegramApi,
        allowed_chats: set[int],
        llm: LLMClient,
        tools: ToolProvider,
        attachments: AttachmentStore,
        *,
        clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], None] = sleep,
    ) -> None:
        self._api = api
        self._allowed_chats = allowed_chats
        self._llm = llm
        self._tools = tools
        self._attachments = attachments
        self._clock = clock
        self._sleep = sleep
        self._sessions: dict[int, ChatSession] = {}
        self._mcp_unavailable = False

    def run(self) -> int:
        offset = 0
        delay = 1
        try:
            while True:
                try:
                    updates = self._api.get_updates(offset)
                    for update in sorted(updates, key=lambda update: update["update_id"]):
                        update_id = int(update["update_id"])
                        if update_id < offset:
                            continue
                        try:
                            self._handle_update(update)
                        finally:
                            offset = update_id + 1
                except TelegramError as exc:
                    if exc.code == 401:
                        logger.error("Telegram 401: invalid bot token")
                        return 1
                    if exc.code == 409:
                        logger.error("Telegram 409: another poller or webhook is active")
                        return 1
                    logger.warning("Telegram request failed; retrying polling in %d s", delay)
                    self._sleep(delay)
                    delay = min(delay * 2, 60)
                else:
                    delay = 1
        except KeyboardInterrupt:
            return 0

    def _session(self, chat_id: int, *, reset: bool = False) -> ChatSession:
        now = self._clock()
        session = self._sessions.get(chat_id)
        if reset or session is None or now - session.last_active >= SESSION_TTL:
            session = ChatSession(AssistantSession(self._llm, self._tools, self._attachments), now)
            self._sessions[chat_id] = session
        return session

    def _handle_update(self, update: JsonObject) -> None:
        message = update.get("message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat")
        if not isinstance(chat, dict):
            return
        chat_id = chat.get("id")
        if type(chat_id) is not int:
            return
        if chat.get("type") != "private" or chat_id not in self._allowed_chats:
            logger.warning("unauthorized chat_id=%d", chat_id)
            return

        if self._mcp_unavailable:
            self._api.send_message(chat_id, ASSISTANT_FAILSAFE_REPLY)
            return

        session = self._session(chat_id, reset=message.get("text") == "/reset")
        try:
            response = self._message(chat_id, session.assistant, message)
        except TelegramError:
            raise
        except Exception:
            logger.error("Telegram message processing failed")
            response = ASSISTANT_FAILSAFE_REPLY
        finally:
            session.last_active = self._clock()
        self._api.send_message(chat_id, response)

    def _message(self, chat_id: int, session: AssistantSession, message: JsonObject) -> str:
        if "document" in message:
            return self._document(chat_id, session, message)
        text = message.get("text")
        if not isinstance(text, str):
            return "Send a text message or a PDF up to 5 MB."
        if match := CONFIRM_COMMAND.fullmatch(text):
            return self._render_reply(session.confirm(f"INV-{match[1]}"))
        if text.lstrip().lower().startswith("/confirm"):
            return HELP
        if len(text) > MAX_INPUT_CHARS:
            return TEXT_LIMIT
        if text == "/start":
            return HELP
        if text == "/reset":
            return "Conversation reset."
        if text == "/balance":
            return self._balance()
        self._api.send_chat_action(chat_id, "typing")
        return self._render_reply(session.send(text))

    def _document(self, chat_id: int, session: AssistantSession, message: JsonObject) -> str:
        document = message["document"]
        size = document.get("file_size") if isinstance(document, dict) else None
        if (
            type(size) is not int
            or not 0 <= size <= MAX_DOCUMENT_BYTES
            or document.get("mime_type") != "application/pdf"
            or not isinstance(document.get("file_id"), str)
        ):
            return PDF_ONLY
        caption = message.get("caption") or "(no message)"
        if not isinstance(caption, str) or len(caption) > MAX_INPUT_CHARS:
            return TEXT_LIMIT

        pdf = self._api.download(self._api.get_file(document["file_id"]))
        if len(pdf) > MAX_DOCUMENT_BYTES or not pdf.startswith(b"%PDF-"):
            return PDF_ONLY
        self._api.send_chat_action(chat_id, "typing")
        return self._render_reply(session.send(caption, [pdf]))

    def _mark_mcp_unavailable(self) -> None:
        if not self._mcp_unavailable:
            logger.error("MCP server unavailable; restart app.telegram_bot")
            self._mcp_unavailable = True

    def _balance(self) -> str:
        try:
            result = self._tools.call_tool("get_cash_balance", {})
        except Exception:
            self._mark_mcp_unavailable()
            return ASSISTANT_FAILSAFE_REPLY
        if not result["ok"]:
            if (result.get("error") or {}).get("code") == "TOOL_UNAVAILABLE":
                self._mark_mcp_unavailable()
                return ASSISTANT_FAILSAFE_REPLY
            return "Cash balance unavailable."
        lines = []
        for row in result["data"]:
            available = format_money(row["available_cents"], row["currency"])
            paid = format_money(row["paid_cents"], row["currency"])
            lines.append(f"{available} available · {paid} paid")
        return "\n".join(lines) or "No cash balances."

    def _render_reply(self, reply: Reply) -> str:
        if reply.failsafe_cause == "TOOL_PROVIDER_ERROR":
            self._mark_mcp_unavailable()
        lines = [reply.text, *reply_lines(reply, lambda invoice_id: f"/confirm_{invoice_id[4:]}")]
        if reply.tool_events:
            events = [f"{event.tool} {_event_label(event)}" for event in reply.tool_events]
            lines.append("🔧 " + " · ".join(events))
        return "\n".join(line for line in lines if line)


def _event_label(event: ToolEvent) -> str:
    # A proposal is the expected outcome of pay_invoice from chat, not a failure (same as the web).
    if event.error_code == "CONFIRMATION_REQUIRED":
        return "awaiting confirmation"
    return "✓" if event.ok else f"✗ {event.error_code}"


def _take_config(environ: MutableMapping[str, str]) -> tuple[str, set[int]]:
    bot_token = environ.pop("TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN is required")
    ids = environ.get("AP_TELEGRAM_ALLOWED_CHAT_IDS", "").split(",")
    if all(re.fullmatch(r"[+-]?[0-9]+", part.strip()) for part in ids):
        with suppress(ValueError):
            return bot_token, {int(part) for part in ids}
    raise ValueError("AP_TELEGRAM_ALLOWED_CHAT_IDS must be a comma-separated list of integers")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(prog="app.telegram_bot")
    parser.add_argument("--db", default=os.getenv("AP_DB_PATH") or "./ap.db")
    parser.add_argument("--inbox", default=os.getenv("AP_INBOX_DIR") or "./inbox")
    parser.add_argument("--llm", default=os.getenv("AP_LLM") or "fake")
    parser.add_argument("--run-llm")
    args = parser.parse_args(argv)

    try:
        token, allowed_chats = _take_config(os.environ)
    except ValueError as exc:
        logger.error("error: %s", exc)
        return 1
    try:
        llm = build_chat_llm(args.llm)
    except BackendUnavailable:
        logger.error("error: chat backend unavailable")
        return 1

    with ExitStack() as stack:
        try:
            params = build_stdio_params(args.db, args.run_llm or args.llm, args.inbox)
            tools = stack.enter_context(McpToolProvider(params))
            tools.list_tools()
        except Exception:
            logger.error("error: MCP server failed to start")
            return 1
        try:
            attachments = InboxAttachmentStore(args.inbox)
        except OSError:
            logger.error("error: inbox unavailable")
            return 1
        return TelegramBot(TelegramApi(token), allowed_chats, llm, tools, attachments).run()


if __name__ == "__main__":
    raise SystemExit(main())
