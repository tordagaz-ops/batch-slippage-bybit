"""A tiny MCP client that speaks to the server process over stdin and stdout.

The SDK's client would hide the wire, and the point of the end-to-end tests is
the wire: one JSON object per line, the handshake first, then ``tools/list`` and
``tools/call``. Nothing here imports the server, so a broken entry point fails
these tests and nothing else does.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MODULE = "mcp_batch_slippage.server"
PROTOCOL_VERSION = "2025-06-18"


class StdioServer:
    """Start ``python -m mcp_batch_slippage.server`` and talk JSON-RPC to it."""

    def __init__(self, env: dict[str, str] | None = None, timeout: float = 45.0) -> None:
        self.timeout = timeout
        self._next_id = 0
        environment = dict(os.environ)
        environment.update(
            {
                "PYTHONPATH": str(ROOT / "src"),
                "PYTHONUNBUFFERED": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        environment.pop("MCP_LOCALE", None)
        if env:
            environment.update(env)
        self.stderr: list[str] = []
        self._process = subprocess.Popen(
            [sys.executable, "-m", MODULE],
            cwd=str(ROOT),
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    # -- plumbing --------------------------------------------------------- #

    def _pump_stdout(self) -> None:
        assert self._process.stdout is not None
        for line in self._process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _pump_stderr(self) -> None:
        assert self._process.stderr is not None
        for line in self._process.stderr:
            self.stderr.append(line.rstrip("\n"))

    def _read_message(self, deadline: float) -> dict[str, Any]:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no message within {self.timeout}s; stderr: {self.tail()}")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"no message within {self.timeout}s; stderr: {self.tail()}") from None
            if line is None:
                raise RuntimeError(f"server closed stdout; stderr: {self.tail()}")
            if line.strip():
                return json.loads(line)

    def tail(self, lines: int = 20) -> str:
        return " | ".join(self.stderr[-lines:])

    def send(self, message: dict[str, Any]) -> None:
        assert self._process.stdin is not None
        self._process.stdin.write(json.dumps(message) + "\n")
        self._process.stdin.flush()

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        deadline = time.monotonic() + self.timeout
        while True:
            answer = self._read_message(deadline)
            if answer.get("id") == request_id:
                return answer
            # A notification or a log line; keep reading until our id arrives.

    def raw(self, message: dict[str, Any]) -> dict[str, Any]:
        """Send a hand-rolled message and return whatever comes back."""
        self.send(message)
        deadline = time.monotonic() + self.timeout
        return self._read_message(deadline)

    # -- protocol --------------------------------------------------------- #

    def initialize(self) -> dict[str, Any]:
        answer = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pytest-stdio", "version": "0"},
            },
        )
        self.notify("notifications/initialized")
        return answer

    def list_tools(self) -> list[dict[str, Any]]:
        return self.request("tools/list").get("result", {}).get("tools", [])

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def payload(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """The tool's answer as a dict; fails loudly if the call raised."""
        answer = self.call(name, arguments)
        if "error" in answer:
            raise AssertionError(f"{name} answered a JSON-RPC error: {answer['error']}")
        result = answer.get("result", {})
        if result.get("isError"):
            raise AssertionError(f"{name} raised inside the server: {result}")
        content = result.get("content") or []
        if not content:
            raise AssertionError(f"{name} answered no content")
        return json.loads(content[0].get("text") or "{}")

    # -- lifecycle -------------------------------------------------------- #

    def stop(self) -> None:
        if self._process.poll() is not None:
            return
        try:
            if self._process.stdin:
                self._process.stdin.close()
        except Exception:  # pragma: no cover - closing a dead pipe is fine
            pass
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self._process.kill()
            self._process.wait(timeout=10)

    def __enter__(self) -> "StdioServer":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()
