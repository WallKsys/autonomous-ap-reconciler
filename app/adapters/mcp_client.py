"""MCP ToolProvider and InboxAttachmentStore adapters (spec 012)."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server import MCPServer

from app.application import MAX_DOCUMENT_BYTES

logger = logging.getLogger("app.adapters.mcp_client")


def build_stdio_params(
    db_path: str,
    llm: str,
    inbox_path: str,
    executable: str = sys.executable,
    env: dict[str, str] | None = None,
) -> StdioServerParameters:
    """Build standard StdioServerParameters for launching ap-mcp server."""
    return StdioServerParameters(
        command=executable,
        args=[
            "-m",
            "app.mcp_server",
            "--db",
            db_path,
            "--llm",
            llm,
            "--inbox",
            inbox_path,
        ],
        env=env if env is not None else os.environ.copy(),
    )


class InboxAttachmentStore:
    """Validates uploaded PDFs and writes upload-<sha256[:16]>.pdf into inbox folder."""

    def __init__(self, inbox_dir: Path | str) -> None:
        self._inbox_dir = Path(inbox_dir)
        self._inbox_dir.mkdir(parents=True, exist_ok=True)

    def save(self, pdf: bytes) -> str:
        if not pdf.startswith(b"%PDF-"):
            raise ValueError("file is not a valid PDF (missing %PDF- magic bytes)")
        if len(pdf) > MAX_DOCUMENT_BYTES:
            raise ValueError(f"file exceeds maximum size of {MAX_DOCUMENT_BYTES} bytes")

        digest = hashlib.sha256(pdf).hexdigest()[:16]
        filename = f"upload-{digest}.pdf"
        dest = self._inbox_dir / filename
        if not dest.exists():
            dest.write_bytes(pdf)
        return filename


class McpToolProvider:
    """ToolProvider over MCP Client (stdio subprocess or in-memory MCPServer)."""

    def __init__(
        self,
        target: StdioServerParameters | MCPServer,
        default_timeout_s: float = 30.0,
        pay_timeout_s: float = 240.0,
    ) -> None:
        self._target = target
        self._default_timeout_s = default_timeout_s
        self._pay_timeout_s = pay_timeout_s

        self._loop = asyncio.new_event_loop()
        self._queue: (
            asyncio.Queue[tuple[str, Any, concurrent.futures.Future[Any]] | None] | None
        ) = None
        self._ready_event = threading.Event()
        self._init_error: Exception | None = None

        self._closed = False
        self._crashed = False
        self._lock = threading.Lock()

        self._thread = threading.Thread(target=self._run_loop, name="mcp-client-loop", daemon=True)
        self._thread.start()

        # Wait until the worker has entered client session
        self._ready_event.wait(timeout=60.0)
        if self._init_error is not None:
            raise self._init_error

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._session_worker())
        finally:
            with getattr(self, "_lock", threading.Lock()):
                self._crashed = True
            self._loop.close()

    async def _session_worker(self) -> None:
        self._queue = asyncio.Queue()
        try:
            async with Client(self._target) as client:
                self._ready_event.set()
                while True:
                    item = await self._queue.get()
                    if item is None:
                        break
                    action, args, fut = item
                    try:
                        if action == "list":
                            tools_res = await client.list_tools()
                            tools_data: list[dict[str, Any]] = [
                                {
                                    "name": t.name,
                                    "description": t.description or "",
                                    "input_schema": t.input_schema or {"type": "object"},
                                }
                                for t in tools_res.tools
                            ]
                            fut.set_result(tools_data)
                        elif action == "call":
                            name, arguments = args
                            call_res = await client.call_tool(name, arguments)
                            fut.set_result(call_res)
                    except Exception as exc:
                        if not fut.done():
                            fut.set_exception(exc)
        except Exception as exc:
            self._init_error = exc
            self._ready_event.set()
        finally:
            with self._lock:
                self._crashed = True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True

        if self._queue is not None and self._loop.is_running():
            try:
                self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
            except Exception as exc:
                logger.debug("McpToolProvider close queue put ignored: %s", exc)
        self._thread.join(timeout=5.0)

    def __enter__(self) -> McpToolProvider:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def list_tools(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed or self._crashed or self._queue is None or not self._loop.is_running():
                raise RuntimeError("McpToolProvider is closed or unavailable")

        fut: concurrent.futures.Future[list[dict[str, Any]]] = concurrent.futures.Future()
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, ("list", (), fut))
        except Exception as exc:
            raise RuntimeError("McpToolProvider loop is closed or unavailable") from exc
        t = min(self._default_timeout_s, 1.0) if self._crashed else self._default_timeout_s
        return fut.result(timeout=t)

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if self._closed or self._crashed or self._queue is None or not self._loop.is_running():
                return {
                    "ok": False,
                    "data": None,
                    "error": {
                        "code": "TOOL_UNAVAILABLE",
                        "message": "MCP client is closed or unavailable",
                        "retryable": False,
                    },
                }

        timeout = self._pay_timeout_s if name == "pay_invoice" else self._default_timeout_s
        if self._crashed:
            timeout = min(timeout, 1.0)

        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        try:
            payload = ("call", (name, arguments), fut)
            self._loop.call_soon_threadsafe(self._queue.put_nowait, payload)
        except Exception:
            return {
                "ok": False,
                "data": None,
                "error": {
                    "code": "TOOL_UNAVAILABLE",
                    "message": "MCP client loop is closed or unavailable",
                    "retryable": False,
                },
            }
        try:
            res = fut.result(timeout=timeout)
            if res.is_error:
                # Schema validation failure or argument error while session is alive (Agregado A)
                return {
                    "ok": False,
                    "data": None,
                    "error": {
                        "code": "INVALID_INPUT",
                        "message": "arguments rejected by tool schema",
                        "retryable": False,
                    },
                }

            if isinstance(res.structured_content, dict):
                return res.structured_content
            # Fallback if text content contains JSON
            if res.content and hasattr(res.content[0], "text"):
                try:
                    raw_text = res.content[0].text
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, dict):
                        return parsed
                except Exception as exc:
                    logger.debug("Failed parsing text content as JSON: %s", exc)
            return {
                "ok": False,
                "data": None,
                "error": {
                    "code": "TOOL_UNAVAILABLE",
                    "message": "Invalid response format from tool",
                    "retryable": False,
                },
            }
        except Exception:
            return {
                "ok": False,
                "data": None,
                "error": {
                    "code": "TOOL_UNAVAILABLE",
                    "message": "tool execution failed or timed out",
                    "retryable": False,
                },
            }
