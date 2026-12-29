"""Interactive MCP confirmation for home_car only. No approval in model-visible arguments."""

import json
import os
import secrets
import select
from time import monotonic

TIMEOUT = 45


class CarInput:
    """Allow one nested elicitation during a synchronous tools/call, without a worker or timer."""

    def __init__(self, service, source, output):
        self.service = service
        self.fd = source.fileno()
        self.output = output
        self.buffer = bytearray()
        self.request_id = None

    def _line(self, deadline=None):
        while b"\n" not in self.buffer:
            if deadline is not None:
                left = deadline - monotonic()
                if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                    return None
            block = os.read(self.fd, 65536)
            if not block:
                return None
            self.buffer.extend(block)
        raw, _, self.buffer = self.buffer.partition(b"\n")
        return raw.decode("utf-8")

    def __iter__(self):
        while (raw := self._line()) is not None:
            try:
                msg = json.loads(raw)
            except ValueError:
                yield raw  # Leave standard parse errors to the common MCP handler.
                continue
            if isinstance(msg, dict) and msg.get("jsonrpc") == "2.0":
                method = msg.get("method")
                if not method and ("result" in msg or "error" in msg):
                    continue  # Late response to an expired request. Never reuse it.
                if method == "initialize":
                    params = msg.get("params")
                    caps = params.get("capabilities") if isinstance(params, dict) else None
                    modes = caps.get("elicitation") if isinstance(caps, dict) else None
                    forms = isinstance(modes, dict) and (not modes or isinstance(modes.get("form"), dict))
                    self.service.confirm_climate = self.confirm if forms else None
                self.request_id = msg.get("id") if method == "tools/call" else None
            yield raw
            self.request_id = None

    def _send(self, message):
        self.output.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        self.output.flush()

    def confirm(self, message: str) -> bool:
        if self.request_id is None:
            return False
        rid = secrets.token_hex(16)
        schema = {"type": "object", "required": ["approve"], "properties": {
            "approve": {"type": "boolean", "title": "确认本次前排空调操作", "default": False},
        }}
        deadline = monotonic() + TIMEOUT
        self._send({"id": rid, "method": "elicitation/create", "params": {
            "message": message, "requestedSchema": schema,
        }})
        while monotonic() < deadline and (raw := self._line(deadline)) is not None:
            try:
                reply = json.loads(raw)
            except ValueError:
                return False
            if not isinstance(reply, dict) or reply.get("jsonrpc") != "2.0":
                return False
            if "method" in reply:
                if reply["method"] == "notifications/cancelled":
                    params = reply.get("params")
                    if not isinstance(params, dict) or params.get("requestId") == self.request_id:
                        return False
                if reply.get("id") is not None:
                    # Process pings, but never nest or silently queue a second operation.
                    body = ({"result": {}} if reply["method"] == "ping" else
                            {"error": {"code": -32000, "message": "正在等待空调操作确认，未处理新请求。"}})
                    self._send({"id": reply["id"], **body})
                continue
            result = reply.get("result")
            if reply.get("id") != rid or "error" in reply or not isinstance(result, dict):
                return False
            content = result.get("content")
            return (monotonic() < deadline and result.get("action") == "accept"
                    and isinstance(content, dict) and set(content) == {"approve"} and content["approve"] is True)
        return False
