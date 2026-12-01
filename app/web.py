"""HTTP composition for the conversational assistant and its PWA shell."""

from __future__ import annotations

import argparse
import base64
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from threading import Lock
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from app.adapters.mcp_client import InboxAttachmentStore, McpToolProvider, build_stdio_params
from app.agent.assistant import AssistantSession, Reply, ToolProvider
from app.agent.orchestrator import LLMClient
from app.agent.prompts import ASSISTANT_FAILSAFE_REPLY
from app.application import MAX_DOCUMENT_BYTES
from app.cli import BackendUnavailable, _build_chat_llm, format_money

logger = logging.getLogger(__name__)

STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'"
)
MAX_BODY_BYTES = 7_000_000
SESSION_TTL = 30 * 60
MAX_SESSIONS = 5
INVOICE_ID = re.compile(r"INV-\d{3}", re.ASCII)
AUDIT_PATH = re.compile(r"/api/invoices/(INV-\d{3})/audit", re.ASCII)
HOST_HEADER = re.compile(r"(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::[0-9]{1,5})?", re.ASCII)


class RequestError(Exception):
    def __init__(self, status: HTTPStatus) -> None:
        self.status = status


@dataclass
class WebSession:
    assistant: AssistantSession
    last_used: float
    busy: bool = False


class WebAttachmentStore(InboxAttachmentStore):
    """Serialize saves so concurrent uploads cannot expose a partially written PDF."""

    def __init__(self, inbox: str) -> None:
        super().__init__(inbox)
        self._lock = Lock()

    def save(self, pdf: bytes) -> str:
        with self._lock:
            return super().save(pdf)


class WebServer(ThreadingHTTPServer):
    def __init__(
        self,
        address: tuple[str, int],
        token: str,
        public_hosts: list[str],
        llm: LLMClient,
        provider: ToolProvider,
        store: InboxAttachmentStore,
    ) -> None:
        self._token = token
        self._authorization = f"Bearer {token}".encode()
        self.allowed_hosts = {
            host.lower().strip("[]")
            for host in ("localhost", "127.0.0.1", address[0], *public_hosts)
        }
        self.provider = provider
        self._llm = llm
        self._store = store
        self._sessions: dict[str, WebSession] = {}
        self._lock = Lock()
        self._mcp_unavailable = False
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, WebHandler)

    def get_request(self) -> tuple[socket.socket, Any]:
        connection, address = super().get_request()
        connection.settimeout(300)
        return connection, address

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.warning("HTTP connection failed")

    def authorized(self, authorization: str) -> bool:
        return hmac.compare_digest(authorization.encode(), self._authorization)

    def _expire(self, now: float) -> None:
        for sid, session in list(self._sessions.items()):
            if not session.busy and now - session.last_used >= SESSION_TTL:
                del self._sessions[sid]

    def create_session(self) -> str:
        with self._lock:
            now = monotonic()
            self._expire(now)
            if len(self._sessions) >= MAX_SESSIONS:
                idle = {sid: s.last_used for sid, s in self._sessions.items() if not s.busy}
                if not idle:
                    raise RequestError(HTTPStatus.SERVICE_UNAVAILABLE)
                del self._sessions[min(idle, key=idle.__getitem__)]
            sid = secrets.token_urlsafe(24)
            self._sessions[sid] = WebSession(
                AssistantSession(self._llm, self.provider, self._store), now
            )
            return sid

    @contextmanager
    def use_session(self, sid: Any) -> Iterator[AssistantSession]:
        if not isinstance(sid, str) or not sid:
            raise RequestError(HTTPStatus.BAD_REQUEST)
        with self._lock:
            self._expire(monotonic())
            session = self._sessions.get(sid)
            if session is None:
                raise RequestError(HTTPStatus.NOT_FOUND)
            if session.busy:
                raise RequestError(HTTPStatus.CONFLICT)
            session.busy = True
        try:
            yield session.assistant
        finally:
            with self._lock:
                session.last_used = monotonic()
                session.busy = False

    def log_mcp_unavailable(self) -> None:
        with self._lock:
            if not self._mcp_unavailable:
                logger.error("MCP server unavailable; restart app.web")
                self._mcp_unavailable = True

    @property
    def mcp_unavailable(self) -> bool:
        with self._lock:
            return self._mcp_unavailable

    def read_tool(self, name: str, **arguments: str) -> Any:
        if self.mcp_unavailable:
            raise RequestError(HTTPStatus.INTERNAL_SERVER_ERROR)
        envelope = self.provider.call_tool(name, arguments)
        if envelope["ok"]:
            return envelope["data"]
        code = envelope["error"]["code"]
        if code == "TOOL_UNAVAILABLE":
            self.log_mcp_unavailable()
        raise RequestError(
            HTTPStatus.NOT_FOUND if code == "NOT_FOUND" else HTTPStatus.INTERNAL_SERVER_ERROR
        )


def _money(cents: int, currency: str) -> str:
    sign = "-" if cents < 0 else ""
    return sign + format_money(abs(cents), currency).split(" ", 1)[0]


def _reply_json(reply: Reply) -> dict[str, Any]:
    proposals = []
    for proposal in reply.proposals:
        fields = asdict(proposal)
        fields["amount"] = _money(fields.pop("amount_cents"), proposal.currency)
        second = fields.pop("amount_due_2_cents")
        fields["amount_due_2"] = _money(second, proposal.currency) if second is not None else None
        proposals.append(fields)
    payment = reply.payment_result
    if payment is not None and isinstance(payment.get("receipt"), dict):
        receipt = dict(payment["receipt"])
        receipt["amount"] = _money(receipt.pop("amount_cents"), receipt["currency"])
        payment = {**payment, "receipt": receipt}
    return {
        "text": reply.text,
        "tool_events": [
            {"tool": ev.tool, "ok": ev.ok, "error_code": ev.error_code} for ev in reply.tool_events
        ],
        "failsafe_cause": reply.failsafe_cause,
        "proposals": proposals,
        "payment_result": payment,
        "attachment_refs": reply.attachment_refs,
        "ingested": reply.ingested,
    }


def _attachment(body: dict[str, Any]) -> list[bytes]:
    if "attachment_b64" not in body:
        return []
    encoded = body["attachment_b64"]
    if not isinstance(encoded, str):
        raise RequestError(HTTPStatus.BAD_REQUEST)
    try:
        pdf = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise RequestError(HTTPStatus.BAD_REQUEST) from None
    if len(pdf) > MAX_DOCUMENT_BYTES or not pdf.startswith(b"%PDF-"):
        raise RequestError(HTTPStatus.BAD_REQUEST)
    return [pdf]


def _audit_summary(server: WebServer, invoice_id: str) -> dict[str, Any]:
    data = server.read_tool("get_audit_trail", invoice_id=invoice_id)
    invoice = data["invoice"]
    intake = data["intake"]
    payment = None
    if data["payments"]:
        paid = data["payments"][0]
        # Audit rows omit the destination; the MCP status view exposes a masked receipt.
        receipt = server.read_tool("get_invoice_status", invoice_id=invoice_id)["receipt"]
        payment = {
            "payment_id": paid["payment_id"],
            "amount": _money(paid["amount_cents"], paid["currency"]),
            "masked_destination": receipt["masked_destination"],
        }
    runs = []
    for run in data["runs"]:
        steps = run["steps"]
        runs.append(
            {
                "run_id": run["run_id"],
                "steps": len(steps),
                "final_tool": steps[-1]["tool_name"] if steps else None,
            }
        )
    reasons = invoice.get("review_reason")
    return {
        "invoice_id": invoice_id,
        "status": invoice["status"],
        "origin": {key: intake[key] for key in ("filename", "outcome")} if intake else None,
        "runs": runs,
        "review_reasons": reasons.split(",") if reasons else [],
        "payment": payment,
    }


class WebHandler(BaseHTTPRequestHandler):
    server: WebServer

    def log_message(self, format: str, *args: Any) -> None:
        # The default error and request-line logs can contain client data.
        pass

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        method = getattr(self, "command", None)
        path = self._path()
        known_path = (
            path in STATIC
            or path
            in {
                "/api/session",
                "/api/chat",
                "/api/confirm",
                "/api/balance",
            }
            or AUDIT_PATH.fullmatch(path)
        )
        logger.info(
            "%s %s %s",
            method if method in {"GET", "POST", "HEAD", "OPTIONS", "PUT", "PATCH"} else "-",
            path.replace(self.server._token, "[redacted]") if known_path else "-",
            code,
        )

    def _path(self) -> str:
        # BaseHTTPRequestHandler collapses leading slashes; use the original target.
        parts = getattr(self, "requestline", "").split()
        return parts[1].partition("?")[0] if len(parts) >= 2 else ""

    def _respond(self, status: HTTPStatus, mime: str, content: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self._path().startswith("/api/"):
            self.send_header("Cache-Control", "no-store")
        if self._path() == "/sw.js" and status == HTTPStatus.OK:
            self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(content)

    def _json(self, status: HTTPStatus, content: Any) -> None:
        self._respond(status, "application/json", json.dumps(content).encode())

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        status = HTTPStatus(code)
        self._json(status, {"error": {"code": status.name, "message": status.phrase}})

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        try:
            self._guard()
        except RequestError as exc:
            self.send_error(exc.status)
            return False
        return True

    def _guard(self) -> None:
        hosts = self.headers.get_all("Host", [])
        host = hosts[0] if len(hosts) == 1 else ""
        match = HOST_HEADER.fullmatch(host.lower())
        if match is None or match[1].strip("[]") not in self.server.allowed_hosts:
            raise RequestError(HTTPStatus.MISDIRECTED_REQUEST)
        origins = self.headers.get_all("Origin", [])
        if origins:
            try:
                origin = urlsplit(origins[0])
            except ValueError:
                raise RequestError(HTTPStatus.FORBIDDEN) from None
            if (
                len(origins) != 1
                or not origin.scheme
                or origin.netloc != host
                or origin.path
                or origin.query
                or origin.fragment
            ):
                raise RequestError(HTTPStatus.FORBIDDEN)
        if self._path().startswith("/api/"):
            auth = self.headers.get_all("Authorization", [])
            if len(auth) != 1 or not self.server.authorized(auth[0]):
                raise RequestError(HTTPStatus.UNAUTHORIZED)
        if self.command == "POST":
            content_types = self.headers.get_all("Content-Type", [])
            if len(content_types) != 1 or self.headers.get_content_type() != "application/json":
                raise RequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)

    def _body(self) -> dict[str, Any]:
        lengths = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get("Transfer-Encoding") is not None
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]+", lengths[0])
        ):
            raise RequestError(HTTPStatus.BAD_REQUEST)
        length = lengths[0].lstrip("0") or "0"
        if len(length) > len(str(MAX_BODY_BYTES)) or int(length) > MAX_BODY_BYTES:
            raise RequestError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        try:
            raw = self.rfile.read(int(length))
            if len(raw) != int(length):
                raise RequestError(HTTPStatus.BAD_REQUEST)
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise RequestError(HTTPStatus.BAD_REQUEST) from None
        if not isinstance(body, dict):
            raise RequestError(HTTPStatus.BAD_REQUEST)
        return body

    def _post(self, path: str) -> dict[str, Any]:
        if path not in {"/api/session", "/api/chat", "/api/confirm"}:
            raise RequestError(HTTPStatus.NOT_FOUND)
        body = self._body()
        if path == "/api/session":
            return {"session_id": self.server.create_session()}
        if path == "/api/confirm":
            invoice_id = body.get("invoice_id")
            if not isinstance(invoice_id, str) or not INVOICE_ID.fullmatch(invoice_id):
                raise RequestError(HTTPStatus.BAD_REQUEST)
            return self._message(body, invoice_id=invoice_id)
        else:
            text = body.get("text")
            if not isinstance(text, str) or len(text) > 4000:
                raise RequestError(HTTPStatus.BAD_REQUEST)
            return self._message(body, text=text)

    def _message(
        self, body: dict[str, Any], *, text: str = "", invoice_id: str | None = None
    ) -> dict[str, Any]:
        with self.server.use_session(body.get("session_id")) as assistant:
            attachments = _attachment(body) if invoice_id is None else []
            if self.server.mcp_unavailable:
                reply = Reply(text=ASSISTANT_FAILSAFE_REPLY, failsafe_cause="TOOL_PROVIDER_ERROR")
            elif invoice_id is None:
                reply = assistant.send(text, attachments)
            else:
                reply = assistant.confirm(invoice_id)
            if reply.failsafe_cause == "TOOL_PROVIDER_ERROR":
                self.server.log_mcp_unavailable()
        return _reply_json(reply)

    def _get_api(self, path: str) -> Any:
        audit = AUDIT_PATH.fullmatch(path)
        if audit is None and path != "/api/balance":
            raise RequestError(HTTPStatus.NOT_FOUND)
        ids = parse_qs(self.path.partition("?")[2]).get("session_id", [])
        with self.server.use_session(ids[0] if len(ids) == 1 else None) as assistant:
            if audit is not None:
                if audit[1] not in assistant.scope:
                    raise RequestError(HTTPStatus.NOT_FOUND)
                return _audit_summary(self.server, audit[1])
            rows = self.server.read_tool("get_cash_balance")
            return [
                {
                    "currency": row["currency"],
                    "available": _money(row["available_cents"], row["currency"]),
                    "paid": _money(row["paid_cents"], row["currency"]),
                }
                for row in rows
            ]

    def _dispatch(self) -> None:
        path = self._path()
        try:
            if self.command == "POST":
                self._json(HTTPStatus.OK, self._post(path))
            elif path.startswith("/api/") and self.command == "GET":
                self._json(HTTPStatus.OK, self._get_api(path))
            elif path in STATIC:
                filename, mime = STATIC[path]
                self._respond(
                    HTTPStatus.OK, mime, files("app.static").joinpath(filename).read_bytes()
                )
            else:
                raise RequestError(HTTPStatus.NOT_FOUND)
        except RequestError as exc:
            self.send_error(exc.status)
        except OSError as exc:
            if not isinstance(exc, (ConnectionError, TimeoutError)):
                self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
        except Exception:
            self.send_error(HTTPStatus.INTERNAL_SERVER_ERROR)

    do_GET = _dispatch
    do_HEAD = _dispatch
    do_POST = _dispatch


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(prog="app.web")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--token", default=os.getenv("AP_WEB_TOKEN"))
    parser.add_argument("--public-host", action="append", default=[])
    parser.add_argument("--db", default=os.getenv("AP_DB_PATH") or "./ap.db")
    parser.add_argument("--inbox", default=os.getenv("AP_INBOX_DIR") or "./inbox")
    parser.add_argument("--llm", default=os.getenv("AP_LLM") or "fake")
    parser.add_argument("--run-llm")
    args = parser.parse_args(argv)
    token = args.token
    if not token:
        if not _loopback(args.host):
            logger.error("error: bearer token required for non-loopback host")
            return 1
        token = secrets.token_urlsafe(32)
    if not re.fullmatch(r"[!-~]+", token):
        logger.error("error: invalid bearer token")
        return 1

    try:
        llm = _build_chat_llm(args.llm)
    except BackendUnavailable:
        logger.error("error: chat backend unavailable")
        return 1
    with ExitStack() as stack:
        try:
            env = {key: value for key, value in os.environ.items() if key != "AP_WEB_TOKEN"}
            params = build_stdio_params(args.db, args.run_llm or args.llm, args.inbox, env=env)
            provider = stack.enter_context(McpToolProvider(params))
            provider.list_tools()
        except Exception:
            logger.error("error: MCP server failed to start")
            return 1
        try:
            server = stack.enter_context(
                WebServer(
                    (args.host, args.port),
                    token,
                    args.public_host,
                    llm,
                    provider,
                    WebAttachmentStore(args.inbox),
                )
            )
        except (OSError, OverflowError):
            logger.error("error: HTTP server failed to start")
            return 1
        host = f"[{args.host}]" if ":" in args.host else args.host
        logger.info("Open http://%s:%d/#token=%s", host, server.server_port, quote(token, safe=""))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
