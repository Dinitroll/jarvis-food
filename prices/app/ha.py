"""Minimal Home Assistant WebSocket client (standard library only).

Connects through the Supervisor proxy with SUPERVISOR_TOKEN, lets the app
call services (with responses), fire events and subscribe to one event
type. Reconnects on its own.
"""

import base64
import json
import logging
import os
import socket
import struct
import threading
import time

log = logging.getLogger("ha")

HOST = os.environ.get("HA_WS_HOST", "supervisor")
PORT = int(os.environ.get("HA_WS_PORT", "80"))
PATH = os.environ.get("HA_WS_PATH", "/core/websocket")


class HAClient:
    def __init__(self, token, on_event=None, event_type=None):
        self.token = token
        self.on_event = on_event
        self.event_type = event_type
        self.sock = None
        self.send_lock = threading.Lock()
        self.next_id = 1
        self.pending = {}
        self.connected = threading.Event()
        self.last_error = None

    # ---------------- framing ----------------
    def _send_frame(self, payload, opcode=0x1):
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        header = bytearray([0x80 | opcode])
        length = len(data)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self.send_lock:
            self.sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("socket closed")
            buf += chunk
        return buf

    def _recv_message(self):
        parts = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                mask = self._recv_exact(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(self._recv_exact(length)))
            else:
                data = self._recv_exact(length)
            if opcode == 0x8:
                raise ConnectionError("server closed")
            if opcode == 0x9:  # ping
                self._send_frame(data, 0xA)
                continue
            if opcode == 0xA:
                continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8")

    # ---------------- connection ----------------
    def _connect(self):
        sock = socket.create_connection((HOST, PORT), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {PATH} HTTP/1.1\r\nHost: {HOST}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {self.token}\r\n\r\n"
        )
        sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(1024)
            if not chunk:
                raise ConnectionError("no handshake")
            resp += chunk
        if b" 101 " not in resp.split(b"\r\n", 1)[0]:
            raise ConnectionError("handshake failed: " + resp.split(b"\r\n", 1)[0].decode(errors="replace"))
        sock.settimeout(None)
        self.sock = sock
        hello = json.loads(self._recv_message())
        if hello.get("type") == "auth_required":
            self._send_frame(json.dumps({"type": "auth", "access_token": self.token}))
            auth = json.loads(self._recv_message())
            if auth.get("type") != "auth_ok":
                raise ConnectionError("auth failed: " + str(auth))

    def run_forever(self):
        delay = 2
        while True:
            try:
                self._connect()
                self.connected.set()
                self.last_error = None
                delay = 2
                log.info("Connected to Home Assistant")
                if self.event_type:
                    threading.Thread(target=self._subscribe, daemon=True).start()
                while True:
                    msg = json.loads(self._recv_message())
                    self._dispatch(msg)
            except Exception as exc:  # pylint: disable=broad-except
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("HA websocket: %s; reconnect in %ss", self.last_error, delay)
            self.connected.clear()
            for slot in list(self.pending.values()):
                slot["error"] = "disconnected"
                slot["event"].set()
            self.pending.clear()
            try:
                if self.sock:
                    self.sock.close()
            except OSError:
                pass
            time.sleep(delay)
            delay = min(delay * 2, 60)

    def _subscribe(self):
        try:
            self.request({"type": "subscribe_events", "event_type": self.event_type}, keep=True)
        except Exception as exc:  # pylint: disable=broad-except
            log.warning("subscribe failed: %s", exc)

    def _dispatch(self, msg):
        if msg.get("type") == "event" and self.on_event:
            data = msg.get("event", {}).get("data", {})
            threading.Thread(target=self.on_event, args=(data,), daemon=True).start()
            return
        slot = self.pending.get(msg.get("id"))
        if slot and msg.get("type") == "result":
            slot["result"] = msg
            slot["event"].set()
            if not slot.get("keep"):
                self.pending.pop(msg.get("id"), None)

    # ---------------- API ----------------
    def request(self, payload, timeout=30, keep=False):
        if not self.connected.wait(timeout):
            raise ConnectionError("Home Assistant is not connected: " + str(self.last_error))
        with self.send_lock:
            msg_id = self.next_id
            self.next_id += 1
        slot = {"event": threading.Event(), "keep": keep}
        self.pending[msg_id] = slot
        self._send_frame(json.dumps({**payload, "id": msg_id}))
        if not slot["event"].wait(timeout):
            self.pending.pop(msg_id, None)
            raise TimeoutError("Home Assistant did not answer")
        if slot.get("error"):
            raise ConnectionError(slot["error"])
        result = slot["result"]
        if not result.get("success"):
            raise RuntimeError(result.get("error", {}).get("message", "request failed"))
        return result.get("result")

    def call_service(self, domain, service, data=None, target=None, return_response=False, timeout=30):
        payload = {"type": "call_service", "domain": domain, "service": service,
                   "service_data": data or {}}
        if target:
            payload["target"] = target
        if return_response:
            payload["return_response"] = True
        result = self.request(payload, timeout=timeout)
        return (result or {}).get("response") if return_response else result

    def fire_event(self, event_type, data):
        return self.request({"type": "fire_event", "event_type": event_type, "event_data": data})
