"""Slice 013 acceptance tests over loopback HTTP."""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

import pytest

from app.adapters.llm_client import ChatFakeLLM
from app.adapters.mcp_client import InboxAttachmentStore, McpToolProvider, build_stdio_params
from app.adapters.sqlite_repo import SqliteRepository, connect, load_seed
from app.agent.prompts import CONFIRMATION_NOT_FOUND_REPLY

TOKEN = "private-web-test-token"  # noqa: S105 - fixture
PUBLIC = "ap.example.test"
ROOT = Path(__file__).resolve().parent.parent
PDF = ROOT / "tests/fixtures/invoices/acme-po110-ok.pdf"
OPENER = build_opener(ProxyHandler({}))


class Provider:
    def __init__(self):
        self.calls = []
        self.entered = threading.Event()
        self.waiting = threading.Semaphore(0)
        self.release = threading.Event()
        self.block = False
        self.error = False
        self.unavailable = False
        self.paid = False

    def list_tools(self):
        self.calls.append(("list_tools", {}))
        if self.block:
            self.entered.set()
            self.waiting.release()
            assert self.release.wait(5)
        if self.error:
            raise RuntimeError("private exception")
        return [
            {"name": name, "description": "", "input_schema": {}}
            for name in (
                "ingest_invoice_pdf",
                "pay_invoice",
                "get_invoice_status",
                "get_cash_balance",
            )
        ]

    def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.unavailable:
            return {"ok": False, "error": {"code": "TOOL_UNAVAILABLE"}}
        invoice = {
            "invoice_id": "INV-011",
            "vendor_name": "ACME Supplies",
            "kind": "B2B",
            "amount_cents": 123456,
            "currency": "USD",
            "status": "PAID",
        }
        receipt = {
            "payment_id": "PAY-1",
            "amount_cents": 123456,
            "currency": "USD",
            "masked_destination": "****1234",
        }
        data = {
            "ingest_invoice_pdf": {"invoice_id": "INV-011", "outcome": "ACCEPTED"},
            "get_invoice_status": {
                **invoice,
                "status": "PAID" if self.paid else "RECEIVED",
                "receipt": receipt,
            },
            "get_cash_balance": [
                {"currency": "USD", "available_cents": 123456, "paid_cents": 123456}
            ],
            "get_audit_trail": {
                "invoice": invoice,
                "intake": None,
                "runs": [],
                "payments": [receipt],
            },
        }
        return {"ok": True, "data": data[name], "error": None}


@contextmanager
def running(tmp_path, provider):
    from app.web import WebServer

    with WebServer(
        ("127.0.0.1", 0),
        TOKEN,
        [PUBLIC],
        ChatFakeLLM(),
        provider,
        InboxAttachmentStore(tmp_path / "inbox"),
    ) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def request(url, path, body=None, *, headers=None, auth=True):
    fields = {"Authorization": f"Bearer {TOKEN}"} if auth else {}
    if body is not None:
        fields["Content-Type"] = "application/json"
    fields.update(headers or {})
    data = (
        body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
    )
    req = Request(url + path, data=data, headers=fields)  # noqa: S310 - loopback
    try:
        response = OPENER.open(req, timeout=10)
    except HTTPError as exc:
        response = exc
    with response:
        raw = response.read()
        if response.headers.get_content_type() == "application/json":
            raw = json.loads(raw)
        return response.code, raw, response.headers


@pytest.fixture
def web(tmp_path):
    provider = Provider()
    with running(tmp_path, provider) as url:
        yield url, provider


def session(url):
    status, result, _ = request(url, "/api/session", {})
    assert status == 200
    return result["session_id"]


def chat(url, sid, text="pay this invoice", **fields):
    return request(url, "/api/chat", {"session_id": sid, "text": text, **fields})


def confirm(url, sid, invoice_id="INV-011", **options):
    return request(url, "/api/confirm", {"session_id": sid, "invoice_id": invoice_id}, **options)


def upload():
    return base64.b64encode(PDF.read_bytes()).decode()


def static_script(name):
    return (ROOT / "app/static" / name).read_text()


@pytest.mark.safety
def test_api_requires_token_constant_time(web, monkeypatch):
    from app import web as module

    url, provider = web
    comparisons = []
    original = module.hmac.compare_digest

    def compare(left, right):
        comparisons.append((left, right))
        return original(left, right)

    monkeypatch.setattr(module.hmac, "compare_digest", compare)
    routes = [
        ("/api/session", {}),
        ("/api/chat", {}),
        ("/api/confirm", {}),
        ("/api/balance", None),
        ("/api/invoices/INV-011/audit", None),
    ]
    for path, body in routes:
        assert request(url, path, body, auth=False)[0] == 401
        assert request(url, path, body, headers={"Authorization": "Bearer wrong"})[0] == 401
    assert len(comparisons) >= len(routes)
    assert not provider.calls


@pytest.mark.safety
def test_non_loopback_without_token_refuses_to_start(monkeypatch, caplog):
    from app.web import main

    monkeypatch.delenv("AP_WEB_TOKEN", raising=False)
    assert main(["--host", "0.0.0.0", "--port", "0"]) == 1  # noqa: S104 - must refuse
    assert "token" in caplog.text.lower()


@pytest.mark.safety
def test_host_origin_and_content_type_guards(web):
    url, _ = web
    for headers, status in [
        ({"Host": "untrusted.example"}, 421),
        ({"Origin": "https://untrusted.example"}, 403),
        ({"Origin": "null"}, 403),
        ({"Content-Type": "text/plain"}, 415),
        ({"Host": PUBLIC, "Origin": f"https://{PUBLIC}"}, 200),
    ]:
        actual, _, fields = request(url, "/api/session", {}, headers=headers)
        assert actual == status
        assert not any(key.lower().startswith("access-control-") for key in fields)


@pytest.mark.safety
def test_body_text_and_attachment_limits(web):
    url, provider = web
    sid = session(url)
    # urllib sends the entire payload before reading the response. Declare the
    # oversized payload to verify the server refuses it before reading any bytes.
    assert request(url, "/api/chat", b"", headers={"Content-Length": "7000001"})[0] == 413
    assert chat(url, sid, "x" * 4001)[0] == 400
    assert chat(url, sid, attachment_b64="bm90IGEgcGRm")[0] == 400
    assert chat(url, sid, attachment_b64=["a", "b"])[0] == 400
    assert chat(url, sid, attachment_b64="!!")[0] == 400
    assert not provider.calls


def test_e2e_chat_attach_pay_and_balance(tmp_path):
    db = tmp_path / "ap.db"
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    conn = connect(str(db))
    try:
        load_seed(conn)
        params = build_stdio_params(str(db), "fake", str(inbox))
        with McpToolProvider(params) as provider, running(tmp_path, provider) as url:
            sid = session(url)
            balance_path = f"/api/balance?session_id={sid}"
            before = next(
                row
                for row in provider.call_tool("get_cash_balance", {})["data"]
                if row["currency"] == "USD"
            )
            status, reply, _ = chat(url, sid, attachment_b64=upload())
            assert status == 200
            (proposal,) = reply["proposals"]
            assert proposal["vendor_name"] == "ACME Supplies"
            assert proposal["amount"] == "2,500.00"
            assert not SqliteRepository(conn).list_all_payments()
            status, paid, _ = confirm(url, sid, proposal["invoice_id"])
            assert status == 200
            assert {"tool": "pay_invoice", "ok": True, "error_code": None} in paid["tool_events"]
            assert paid["payment_result"]["receipt"]["amount"] == "2,500.00"
            assert re.fullmatch(
                r"\*{4}\d{4}", paid["payment_result"]["receipt"]["masked_destination"]
            )
            assert len(SqliteRepository(conn).list_all_payments()) == 1
            after = next(
                row
                for row in provider.call_tool("get_cash_balance", {})["data"]
                if row["currency"] == "USD"
            )
            assert after["available_cents"] == before["available_cents"] - 250000
            status, rows, _ = request(url, balance_path)
            assert status == 200
            assert next(row for row in rows if row["currency"] == "USD")["paid"] == "2,500.00"
            status, audit, _ = request(url, f"/api/invoices/INV-011/audit?session_id={sid}")
            assert status == 200
            assert (
                audit["payment"]["masked_destination"]
                == paid["payment_result"]["receipt"]["masked_destination"]
            )
    finally:
        conn.close()


@pytest.mark.safety
def test_sessions_are_isolated(web):
    url, provider = web
    first, second = session(url), session(url)
    status, reply, _ = chat(url, first, attachment_b64=upload())
    assert status == 200
    assert reply["proposals"][0]["invoice_id"] == "INV-011"
    assert chat(url, second)[1]["proposals"] == []
    assert request(url, f"/api/invoices/INV-011/audit?session_id={second}")[0] == 404
    calls = list(provider.calls)
    assert confirm(url, second)[1]["text"] == CONFIRMATION_NOT_FOUND_REPLY
    assert provider.calls == calls
    assert not any(name == "pay_invoice" for name, _ in calls)


@contextmanager
def inflight(url, provider, sid):
    provider.block = True
    results = []
    thread = threading.Thread(target=lambda: results.append(chat(url, sid, "hello")[0]))
    thread.start()
    try:
        assert provider.entered.wait(5)
        yield
    finally:
        provider.release.set()
        thread.join(10)
    assert results == [200]


@pytest.mark.safety
def test_one_inflight_message_per_session(web):
    url, provider = web
    sid = session(url)
    with inflight(url, provider, sid):
        assert chat(url, sid)[0] == 409


def test_session_cap_and_ttl_eviction(web, monkeypatch):
    from app import web as module

    url, provider = web
    now = 0
    monkeypatch.setattr(module, "monotonic", lambda: now)
    ids = [session(url) for _ in range(5)]
    now += 1
    assert chat(url, ids[0], "hello")[0] == 200
    session(url)
    assert chat(url, ids[1])[0] == 404
    assert chat(url, ids[0], "hello")[0] == 200
    now += 1801
    assert chat(url, ids[0])[0] == 404
    ids = [session(url) for _ in range(5)]
    provider.block = True
    with ThreadPoolExecutor(max_workers=5) as executor:
        pending = [executor.submit(chat, url, sid, "hello") for sid in ids]
        try:
            assert all(provider.waiting.acquire(timeout=5) for _ in ids)
            now += 1801
            assert request(url, "/api/session", {})[0] == 503
            assert all(chat(url, sid)[0] == 409 for sid in ids)
        finally:
            provider.release.set()
        assert all(result.result()[0] == 200 for result in pending)


@pytest.mark.safety
def test_security_headers_on_every_response(web):
    url, _ = web
    for path, body, status in [
        ("/", None, 200),
        ("/missing", None, 404),
        ("/api/session", {}, 200),
        ("/api/chat", {}, 400),
        ("/api/missing", None, 404),
        ("/sw.js", None, 200),
    ]:
        actual, _, headers = request(url, path, body)
        assert actual == status
        csp = headers["Content-Security-Policy"]
        assert "script-src 'self'" in csp and "unsafe-eval" not in csp
        assert "frame-ancestors 'none'" in csp
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Referrer-Policy"] == "no-referrer"
        if path.startswith("/api/"):
            assert headers["Cache-Control"] == "no-store"


@pytest.mark.safety
def test_app_js_never_renders_html():
    script, html = static_script("app.js"), static_script("index.html")
    assert "textContent" in script
    assert not re.search(
        r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\b|new\s+Function", script
    )
    scripts = re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.I | re.S)
    assert scripts and all("src=" in attrs and not body.strip() for attrs, body in scripts)
    assert not re.search(r"\son\w+\s*=", html, re.I)


@pytest.mark.safety
def test_service_worker_never_caches_api():
    script = static_script("sw.js")
    shell = re.search(r"const SHELL = (\[[^\]]+\]);", script)[1]
    assert json.loads(shell) == ["/", "/app.js", "/manifest.webmanifest", "/icon.svg"]
    assert re.search(r'if \(url\.pathname\.startsWith\("/api/"\)\) return;', script)
    assert script.index('startsWith("/api/")') < script.index("caches.match")
    assert not re.search(r"cache\.put\(|caches\.put\(", script)


def test_manifest_is_installable():
    data = json.loads(static_script("manifest.webmanifest"))
    assert data["name"] == "AP Assistant"
    assert data["short_name"] == "AP"
    assert data["start_url"] == "/"
    assert data["display"] == "standalone"
    assert data["background_color"] and data["theme_color"]
    assert {
        "src": "/icon.svg",
        "sizes": "any",
        "purpose": "any maskable",
        "type": "image/svg+xml",
    } in data["icons"]


@pytest.mark.safety
def test_static_routes_fixed_table_no_traversal(web):
    url, _ = web
    for path in ("/../app/web.py", "/static/../x", "/%2e%2e", "//app.js"):
        assert request(url, path)[0] == 404
    for path, mime in [
        ("/", "text/html"),
        ("/app.js", "text/javascript"),
        ("/sw.js", "text/javascript"),
        ("/manifest.webmanifest", "application/manifest+json"),
        ("/icon.svg", "image/svg+xml"),
    ]:
        status, body, headers = request(url, path)
        assert status == 200 and body and headers.get_content_type() == mime
        if path == "/sw.js":
            assert headers["Service-Worker-Allowed"] == "/"


@pytest.mark.safety
def test_errors_are_generic_json(web, monkeypatch):
    url, provider = web
    sid = session(url)

    def fail(*args):
        raise RuntimeError("private exception")

    monkeypatch.setattr(provider, "call_tool", fail)
    status, result, _ = request(url, f"/api/balance?session_id={sid}")
    assert status == 500
    assert set(result) == {"error"} and set(result["error"]) == {"code", "message"}
    assert "private exception" not in str(result) and "Traceback" not in str(result)


@pytest.mark.safety
def test_confirm_endpoint_guards(web):
    url, provider = web
    sid = session(url)
    assert confirm(url, sid, auth=False)[0] == 401
    assert confirm(url, sid, headers={"Origin": "https://untrusted.example"})[0] == 403
    assert confirm(url, sid, headers={"Content-Type": "text/plain"})[0] == 415
    assert confirm(url, sid, "INV-0112")[0] == 400
    assert not provider.calls
    with inflight(url, provider, sid):
        calls = list(provider.calls)
        assert confirm(url, sid)[0] == 409
        assert provider.calls == calls


@pytest.mark.safety
def test_confirmation_card_uses_proposal_fields_only():
    script = static_script("app.js")
    card = re.search(r"^function renderProposal\(p\) \{\n(.*?)^\}", script, re.M | re.S)[1]
    fields = set(re.findall(r"\bp\.(\w+)", card))
    assert (
        {"invoice_id", "vendor_name", "amount", "currency"}
        <= fields
        <= {
            "invoice_id",
            "vendor_name",
            "kind",
            "amount",
            "currency",
            "masked_customer_ref",
            "due_date_1",
            "due_date_2",
            "amount_due_2",
        }
    )
    assert not re.search(r"\.text\b", card)
    assert "textContent" in card
    assert re.search(r'"/api/confirm",\s*\{[^}]*invoice_id:\s*p\.invoice_id\b', card)


@pytest.mark.safety
def test_balance_and_audit_are_preformatted(web):
    url, provider = web
    provider.paid = True
    sid = session(url)
    assert chat(url, sid, "show INV-011")[0] == 200
    status, rows, _ = request(url, f"/api/balance?session_id={sid}")
    assert status == 200 and rows == [
        {"currency": "USD", "available": "1,234.56", "paid": "1,234.56"}
    ]
    status, audit, _ = request(url, f"/api/invoices/INV-011/audit?session_id={sid}")
    assert status == 200 and audit == {
        "invoice_id": "INV-011",
        "status": "PAID",
        "origin": None,
        "runs": [],
        "review_reasons": [],
        "payment": {"payment_id": "PAY-1", "amount": "1,234.56", "masked_destination": "****1234"},
    }
    assert not re.search(r"/\s*100\b|toFixed|Intl\.NumberFormat", static_script("app.js"))


@pytest.mark.safety
def test_request_logs_have_no_query_or_secrets(web, caplog):
    url, _ = web
    caplog.set_level(logging.INFO)
    sid = session(url)
    message = "private message content"
    assert chat(url, sid, message)[0] == 200
    assert request(url, f"/api/balance?session_id={sid}")[0] == 200
    assert "POST /api/chat 200" in caplog.text
    assert "GET /api/balance 200" in caplog.text
    assert not any(secret in caplog.text for secret in ("session_id=", sid, TOKEN, message))


@pytest.mark.safety
def test_mcp_crash_returns_failsafe_and_startup_failure_exits(
    web, monkeypatch, tmp_path, caplog, capfd
):
    from app.web import main

    url, provider = web
    caplog.set_level(logging.INFO)
    provider.unavailable = True
    sid = session(url)
    for _ in range(2):
        status, reply, _ = chat(url, sid, "pay INV-011")
        assert status == 200 and reply["failsafe_cause"] == "TOOL_PROVIDER_ERROR"
    status, reply, _ = confirm(url, sid)
    assert status == 200 and reply["failsafe_cause"] == "TOOL_PROVIDER_ERROR"
    assert caplog.text.count("MCP server unavailable; restart app.web") == 1

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert (
        main(
            [
                "--port",
                "0",
                "--llm",
                "fake",
                "--run-llm",
                "anthropic",
                "--db",
                str(tmp_path / "ap.db"),
                "--inbox",
                str(tmp_path / "inbox"),
            ]
        )
        == 1
    )
    assert "error: MCP server failed to start" in caplog.text
    assert "Traceback" not in caplog.text + capfd.readouterr().err


def test_confirm_button_reenabled_on_failure():
    script = static_script("app.js")
    card = re.search(r"^function renderProposal\(p\) \{\n(.*?)^\}", script, re.M | re.S)[1]
    assert re.search(
        r'await api\("/api/confirm".*?\bcatch\s*\([^)]*\)\s*\{[^}]*'
        r"\bbutton\.disabled\s*=\s*false\b",
        card,
        re.S,
    )
