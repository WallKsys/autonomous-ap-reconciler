"""Slice 014 acceptance tests with scripted Telegram updates and no Telegram network."""

from __future__ import annotations

import json
import os
import traceback
from collections import deque
from importlib import import_module
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError

import pytest

from app.adapters.llm_client import ChatFakeLLM, tool_response
from app.adapters.mcp_client import InboxAttachmentStore, McpToolProvider, build_stdio_params
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.assistant import PaymentProposal, Reply, ToolEvent
from app.agent.orchestrator import ToolCall
from app.agent.prompts import ASSISTANT_FAILSAFE_REPLY, CONFIRMATION_NOT_FOUND_REPLY
from app.application import MAX_DOCUMENT_BYTES
from app.domain import InvoiceKind

TOKEN = "123456:private-fixture"  # noqa: S105 - fixture
CHAT_A, CHAT_B = 101, 202
PDF = Path(__file__).parent / "fixtures/invoices/acme-po110-ok.pdf"
PROPOSAL = "Payment proposal INV-011: ACME Supplies, 2,500.00 USD. Confirm with "
RECEIPT = {
    "payment_id": "PAY-001",
    "amount_cents": 250000,
    "currency": "USD",
    "masked_destination": "****1234",
}
BALANCE = [{"currency": "USD", "available_cents": 123456, "paid_cents": 250000}]


@pytest.fixture
def telegram():
    return import_module("app.telegram_bot")


class Script:
    def __init__(self, *polls, pdf=b"%PDF-content"):
        self.polls = deque(polls)
        self.calls = []
        self.pdf = pdf

    def __call__(self, method, payload=None):
        self.calls.append((method, payload))
        if payload is None:
            assert method == "documents/file_0.pdf"
            return self.pdf
        if method == "getUpdates":
            if not self.polls:
                raise KeyboardInterrupt
            result = self.polls.popleft()
            if isinstance(result, Exception):
                raise result
            if callable(result):
                result = result()
            if isinstance(result, dict):
                return result
        elif method == "getFile":
            result = {"file_path": "documents/file_0.pdf"}
        else:
            assert method in {"sendMessage", "sendChatAction"}
            result = True
        return {"ok": True, "result": result}

    def params(self, method):
        return [payload for name, payload in self.calls if name == method]

    @property
    def messages(self):
        return [p["text"] for p in self.params("sendMessage")]


class SpyLLM(ChatFakeLLM):
    def __init__(self, response=None):
        self.prompts = []
        self.response = response

    def complete(self, system, messages, tools):
        self.prompts.append(json.dumps(messages))
        if self.response is not None:
            return self.response(messages)
        return super().complete(system, messages, tools)


class Provider:
    def __init__(self):
        self.calls = []
        self.unavailable = False

    def list_tools(self):
        return [
            {"name": name, "input_schema": {}}
            for name in (
                "ingest_invoice_pdf",
                "get_invoice_status",
                "get_cash_balance",
                "pay_invoice",
            )
        ]

    def call_tool(self, name, args):
        self.calls.append((name, args))
        if self.unavailable:
            return {"ok": False, "data": None, "error": {"code": "TOOL_UNAVAILABLE"}}
        data = {
            "ingest_invoice_pdf": {"invoice_id": "INV-011", "outcome": "ACCEPTED"},
            "get_invoice_status": {
                "invoice_id": "INV-011",
                "vendor_name": "ACME Supplies",
                "kind": "B2B",
                "status": "RECEIVED",
                "amount_cents": 250000,
                "currency": "USD",
            },
            "pay_invoice": {
                "invoice_id": "INV-011",
                "final_status": "PAID",
                "receipt": RECEIPT,
            },
            "get_cash_balance": BALANCE,
        }
        return {"ok": True, "data": data[name], "error": None}


def update(n, text=None, *, chat_id=CHAT_A, chat_type="private", **fields):
    message = {"chat": {"id": chat_id, "type": chat_type}, **fields}
    if text is not None:
        message["text"] = text
    return {"update_id": n, "message": message}


def document(**overrides):
    return {
        "file_id": "fixture",
        "file_name": "private-original.pdf",
        "file_size": 20,
        "mime_type": "application/pdf",
        **overrides,
    }


def run_bot(telegram, tmp_path, script, *, llm=None, tools=None, allowed=None, **kwargs):
    llm = llm if llm is not None else SpyLLM()
    tools = tools if tools is not None else Provider()
    bot = telegram.TelegramBot(
        telegram.TelegramApi(TOKEN, transport=script),
        {CHAT_A} if allowed is None else allowed,
        llm,
        tools,
        InboxAttachmentStore(tmp_path / "inbox"),
        **kwargs,
    )
    return bot.run(), llm, tools


@pytest.fixture
def real_mcp(tmp_path):
    db = tmp_path / "demo.db"
    conn = connect(str(db))
    try:
        load_seed(conn)
        with McpToolProvider(build_stdio_params(str(db), "fake", str(tmp_path / "inbox"))) as tools:
            yield tools, SqliteRepository(conn)
    finally:
        conn.close()


@pytest.mark.safety
@pytest.mark.parametrize("token,allowed", [(None, "101"), (TOKEN, ""), (TOKEN, "101,who")])
def test_refuses_to_start_without_token_or_allowlist(telegram, monkeypatch, token, allowed):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    if token is not None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", token)
    monkeypatch.setenv("AP_TELEGRAM_ALLOWED_CHAT_IDS", allowed)

    def never_start(*args, **kwargs):
        pytest.fail("Invalid configuration tried to start a client")

    monkeypatch.setattr(telegram, "McpToolProvider", never_start)
    monkeypatch.setattr(telegram, "TelegramApi", never_start)
    assert telegram.main([]) == 1
    assert "TELEGRAM_BOT_TOKEN" not in os.environ


@pytest.mark.safety
def test_unauthorized_or_non_private_chat_is_ignored(telegram, tmp_path, caplog):
    script = Script(
        [
            update(1, chat_id=CHAT_B, document=document(), caption="private caption"),
            update(2, chat_type="group", document=document()),
            update(3, "/balance", chat_id=CHAT_B),
            update(4, "/confirm_011", chat_type="supergroup"),
        ]
    )
    code, llm, provider = run_bot(telegram, tmp_path, script)
    assert code == 0
    assert {name for name, _ in script.calls} == {"getUpdates"}
    assert not llm.prompts
    assert not provider.calls
    assert [record.getMessage() for record in caplog.records] == [
        f"unauthorized chat_id={chat_id}" for chat_id in (CHAT_B, CHAT_A, CHAT_B, CHAT_A)
    ]


def test_e2e_pdf_with_caption_gets_paid(telegram, tmp_path, real_mcp):
    provider, repo = real_mcp
    script = Script(pdf=PDF.read_bytes())

    def balance():
        return next(
            row["available_cents"]
            for row in provider.call_tool("get_cash_balance", {})["data"]
            if row["currency"] == "USD"
        )

    before = balance()

    def confirm():
        assert not repo.list_all_payments()
        assert PROPOSAL + "/confirm_011" in script.messages[0].splitlines()
        assert "pay_invoice awaiting confirmation" in script.messages[0]
        assert "✗ CONFIRMATION_REQUIRED" not in script.messages[0]
        assert balance() == before
        return [update(2, "/confirm_011")]

    script.polls.extend([[update(1, caption="pagá esta factura", document=document())], confirm])
    code, llm, _ = run_bot(telegram, tmp_path, script, tools=provider)
    assert code == 0
    assert "pay_invoice ✓" in script.messages[1]
    assert "2,500.00 USD to ****" in script.messages[1]
    assert len(repo.list_all_payments()) == 1
    assert balance() == before - 250000
    assert script.params("sendChatAction") == [{"chat_id": CHAT_A, "action": "typing"}]
    assert all("private-original.pdf" not in prompt for prompt in llm.prompts)


@pytest.mark.safety
def test_non_pdf_or_oversize_rejected_before_download(telegram, tmp_path):
    script = Script(
        [
            update(1, document=document(mime_type="image/png")),
            update(2, document=document(file_size=MAX_DOCUMENT_BYTES + 1)),
        ]
    )
    _, llm, _ = run_bot(telegram, tmp_path, script)
    assert {name for name, _ in script.calls} == {"getUpdates", "sendMessage"}
    assert len(script.messages) == 2
    assert all("only PDF up to 5 MB" in message for message in script.messages)
    assert not llm.prompts


@pytest.mark.safety
def test_replies_are_plain_text_and_chunked(telegram, tmp_path):
    content = "<script>*_&" + "X" * (9000 - len("<script>*_&"))
    script = Script([update(1, "hello")])
    run_bot(telegram, tmp_path, script, llm=SpyLLM(lambda _: tool_response([], content)))
    assert len(script.messages) == 3
    assert all(len(message) <= 4096 for message in script.messages)
    assert "".join(script.messages) == content
    assert all(set(p) == {"chat_id", "text"} for p in script.params("sendMessage"))


@pytest.mark.safety
def test_token_never_logged_or_leaked(telegram, tmp_path, caplog):
    url = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
    error = OSError(url)
    transport = Script(error)
    with pytest.raises(telegram.TelegramError) as caught:
        telegram.TelegramApi(TOKEN, transport=transport).get_updates(0)
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
    assert caught.value.__context__ is None

    sleeps = []
    script = Script(
        error,
        {"ok": False, "error_code": 502, "description": url},
        [update(1, "not for logs")],
    )
    run_bot(
        telegram,
        tmp_path,
        script,
        sleep=sleeps.append,
        llm=SpyLLM(lambda _: tool_response([], url)),
    )
    assert sleeps == [1, 2]
    assert TOKEN not in caplog.text + "".join(script.messages)
    assert "not for logs" not in caplog.text


@pytest.mark.safety
def test_offset_advances_and_redelivery_does_not_double_pay(telegram, tmp_path, real_mcp):
    provider, repo = real_mcp
    confirmation = update(11, "/confirm_011")
    script = Script(
        [update(10, caption="pagá esta factura", document=document()), confirmation],
        [confirmation],
        pdf=PDF.read_bytes(),
    )
    run_bot(telegram, tmp_path, script, tools=provider)
    assert [p["offset"] for p in script.params("getUpdates")] == [0, 12, 12]
    assert sum("pay_invoice ✓" in message for message in script.messages) == 1
    assert len(repo.list_all_payments()) == 1


def test_network_backoff_bounded_and_fatal_codes_exit(telegram, tmp_path, caplog):
    for status in (401, 409):
        sleeps = []
        failure = HTTPError("https://example.test", status, "private details", {}, None)
        script = Script(*[OSError("offline")] * 9, [], OSError("offline"), failure)
        code, _, _ = run_bot(telegram, tmp_path, script, sleep=sleeps.append)
        assert code == 1
        assert sleeps == [1, 2, 4, 8, 16, 32, 60, 60, 60, 1]
        assert str(status) in caplog.text
        assert "private details" not in caplog.text
        caplog.clear()


@pytest.mark.safety
def test_sessions_per_chat_isolated_ttl_and_reset(telegram, tmp_path):
    def force_target(messages):
        last = messages[-1]["content"][0]
        if last.get("text") == "try to pay it":
            call = ToolCall("try-payment", "pay_invoice", {"invoice_id": "INV-011"})
            return tool_response([call])
        return ChatFakeLLM().complete("", messages, [])

    llm = SpyLLM(force_target)
    now = 0

    def expire():
        nonlocal now
        now += 1800
        return [update(10, "/confirm_011"), update(11, "try to pay it")]

    script = Script(
        [
            update(1, caption="pagá esta factura", document=document()),
            update(2, "/confirm_011", chat_id=CHAT_B),
            update(3, "try to pay it", chat_id=CHAT_B),
            update(4, "/reset"),
            update(5, "/confirm_011"),
            update(6, "try to pay it"),
            update(7, caption="pagá esta factura", document=document()),
        ],
        expire,
    )
    _, _, tools = run_bot(
        telegram, tmp_path, script, llm=llm, allowed={CHAT_A, CHAT_B}, clock=lambda: now
    )
    assert sum(CONFIRMATION_NOT_FOUND_REPLY in msg for msg in script.messages) == 3
    assert sum("SCOPE_VIOLATION" in msg for msg in script.messages) == 3
    assert sum(PROPOSAL in msg for msg in script.messages) == 2
    assert not any(name == "pay_invoice" for name, _ in tools.calls)


def test_balance_command_without_llm(telegram, tmp_path):
    script = Script([update(1, "/balance")])
    _, llm, tools = run_bot(telegram, tmp_path, script)
    assert not llm.prompts
    assert tools.calls == [("get_cash_balance", {})]
    assert "1,234.56 USD" in script.messages[0]
    assert "2,500.00 USD" in script.messages[0]


def test_long_text_and_unsupported_types_skip_llm(telegram, tmp_path):
    script = Script(
        [
            update(1, "x" * 4001),
            update(2, photo=[{}], caption="pay this"),
            update(3, sticker={}),
            update(4, voice={}),
            update(5, caption="x" * 4001, document=document()),
        ]
    )
    _, llm, tools = run_bot(telegram, tmp_path, script)
    assert len(script.messages) == 5
    assert not llm.prompts and not tools.calls
    assert set(name for name, _ in script.calls) == {"getUpdates", "sendMessage"}


@pytest.mark.safety
def test_confirm_command_parsing_without_llm(telegram, tmp_path, monkeypatch):
    confirmations = []

    def confirm(self, invoice_id):
        confirmations.append(invoice_id)
        return Reply(CONFIRMATION_NOT_FOUND_REPLY)

    monkeypatch.setattr(telegram.AssistantSession, "confirm", confirm)
    invalid = [
        "/confirm_11",
        "/confirm_0111",
        "/confirm INV-011 extra",
        "/confirm_011\n",
        "/confirm",
    ]
    script = Script(
        [
            update(1, "/start"),
            update(2, "/confirm_011"),
            update(3, "/confirm INV-012"),
            *[update(n, command) for n, command in enumerate(invalid, 4)],
        ]
    )
    _, llm, tools = run_bot(telegram, tmp_path, script)
    assert confirmations == ["INV-011", "INV-012"]
    assert not llm.prompts and not tools.calls
    assert script.messages[1:3] == [CONFIRMATION_NOT_FOUND_REPLY] * 2
    assert script.messages[3:] == [script.messages[0]] * len(invalid)


@pytest.mark.safety
def test_reply_lines_shared_and_exact(telegram, tmp_path, monkeypatch):
    from app.cli import reply_lines

    reply = Reply(
        "Assistant text",
        tool_events=[ToolEvent("pay_invoice", {}, True)],
        proposals=(
            PaymentProposal(
                "INV-011", "ACME Supplies", InvoiceKind.B2B, 250000, "USD", None, None, None, None
            ),
            PaymentProposal(
                "INV-012",
                "Luz",
                InvoiceKind.UTILITY,
                123456,
                "ARS",
                "****3456",
                "2026-12-15",
                "2026-12-31",
                125000,
            ),
        ),
        payment_result={"receipt": RECEIPT},
    )
    results = []
    for hint in (
        lambda inv: f"/confirm {inv}",
        lambda inv: f"--confirm {inv}",
        lambda inv: f"/confirm_{inv[4:]}",
    ):
        expected = [
            PROPOSAL + hint("INV-011"),
            "Payment proposal INV-012: Luz, 1,234.56 ARS, customer ****3456, "
            f"due 2026-12-15. Confirm with {hint('INV-012')}",
            "Receipt PAY-001: 2,500.00 USD to ****1234",
        ]
        assert reply_lines(reply, hint) == expected
        results = expected

    monkeypatch.setattr(telegram.AssistantSession, "send", lambda *args, **kwargs: reply)
    script = Script([update(1, "hello")])
    run_bot(telegram, tmp_path, script)
    assert script.messages[0].splitlines() == [reply.text, *results, "🔧 pay_invoice ✓"]


@pytest.mark.safety
def test_secrets_removed_from_environment(telegram, monkeypatch):
    from app import web
    from app.cli import BackendUnavailable

    env = {"TELEGRAM_BOT_TOKEN": TOKEN, "AP_TELEGRAM_ALLOWED_CHAT_IDS": "101, 202"}
    telegram._take_config(env)
    assert "TELEGRAM_BOT_TOKEN" not in env
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("AP_TELEGRAM_ALLOWED_CHAT_IDS", "101")
    telegram._take_config(os.environ)
    assert "TELEGRAM_BOT_TOKEN" not in build_stdio_params("db", "fake", "inbox").env

    def build_backend(_):
        assert "AP_WEB_TOKEN" not in os.environ
        assert "AP_WEB_TOKEN" not in build_stdio_params("db", "fake", "inbox").env
        raise BackendUnavailable

    monkeypatch.setenv("AP_WEB_TOKEN", TOKEN)
    monkeypatch.setattr(web, "build_chat_llm", build_backend)
    assert web.main(["--token", "override"]) == 1


@pytest.mark.safety
def test_document_size_required_and_capped(telegram, tmp_path, monkeypatch):
    missing_size = document()
    del missing_size["file_size"]
    script = Script(
        [update(1, document=missing_size), update(2, document=document())],
        pdf=b"%PDF-" + b"x" * (MAX_DOCUMENT_BYTES - 4),
    )
    _, llm, _ = run_bot(telegram, tmp_path, script)
    assert len(script.params("getFile")) == 1
    assert script.calls.count(("documents/file_0.pdf", None)) == 1
    assert all("only PDF up to 5 MB" in message for message in script.messages)
    assert len(script.messages) == 2 and not llm.prompts

    class Download(BytesIO):
        def read(self, size=-1):
            assert size == MAX_DOCUMENT_BYTES + 1
            return super().read(size)

    monkeypatch.setattr(
        "urllib.request.urlopen", lambda req, *, timeout: Download(script.pdf + b"x")
    )
    body = telegram.TelegramApi(TOKEN).download("documents/file_0.pdf")
    assert len(body) == MAX_DOCUMENT_BYTES + 1


@pytest.mark.safety
def test_mcp_crash_and_startup_failure(telegram, tmp_path, monkeypatch, caplog, capfd):
    provider = Provider()
    provider.unavailable = True
    script = Script(
        [update(1, "balance"), update(2, "/balance"), update(3, "/confirm_011"), update(4, "hello")]
    )
    run_bot(telegram, tmp_path, script, tools=provider)
    assert len(script.messages) == 4
    assert all(reply.startswith(ASSISTANT_FAILSAFE_REPLY) for reply in script.messages)
    assert caplog.text.count("MCP server unavailable; restart app.telegram_bot") == 1

    # Also detect an outage when the first command bypasses the LLM.
    script = Script([update(1, "/balance")])
    _, llm, _ = run_bot(telegram, tmp_path, script, tools=provider)
    assert script.messages == [ASSISTANT_FAILSAFE_REPLY]
    assert not llm.prompts

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("AP_TELEGRAM_ALLOWED_CHAT_IDS", str(CHAT_A))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert (
        telegram.main(
            [
                "--llm",
                "fake",
                "--run-llm",
                "anthropic",
                "--db",
                str(tmp_path / "demo.db"),
                "--inbox",
                str(tmp_path / "inbox"),
            ]
        )
        == 1
    )
    assert "error: MCP server failed to start" in caplog.text
    assert "Traceback" not in caplog.text + capfd.readouterr().err


def test_get_updates_params_and_ignored_update_types(telegram, tmp_path, monkeypatch):
    message = update(7, "do not process")["message"]
    script = Script(
        [
            {"update_id": 7, "edited_message": message},
            {"update_id": 8, "channel_post": message},
            {"update_id": 9, "callback_query": {"message": message}},
        ]
    )
    _, llm, tools = run_bot(telegram, tmp_path, script)
    assert script.calls == [
        ("getUpdates", {"offset": offset, "timeout": 50, "allowed_updates": ["message"]})
        for offset in (0, 10)
    ]
    assert not llm.prompts and not tools.calls

    def urlopen(req, *, timeout):
        assert json.loads(req.data) == {"offset": 10, "timeout": 50, "allowed_updates": ["message"]}
        assert timeout == 60
        return BytesIO(b'{"ok":true,"result":[]}')

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    assert telegram.TelegramApi(TOKEN).get_updates(10) == []


def test_proposal_chip_reads_awaiting_confirmation(telegram, tmp_path, monkeypatch):
    reply = Reply(
        "Assistant text",
        tool_events=[
            ToolEvent("ingest_invoice_pdf", {}, True),
            ToolEvent("pay_invoice", {}, False, "CONFIRMATION_REQUIRED"),
            ToolEvent("get_invoice_status", {}, False, "NOT_FOUND"),
        ],
    )
    monkeypatch.setattr(telegram.AssistantSession, "send", lambda *args, **kwargs: reply)
    script = Script([update(1, "hello")])
    run_bot(telegram, tmp_path, script)
    assert script.messages[0].splitlines()[-1] == (
        "🔧 ingest_invoice_pdf ✓ · pay_invoice awaiting confirmation · "
        "get_invoice_status ✗ NOT_FOUND"
    )
