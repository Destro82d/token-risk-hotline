#!/usr/bin/env python3
"""Twilio Conversation Relay server skeleton. Python stdlib only.

One port serves:
  POST /twiml    ConversationRelay TwiML (wss URL from env)
  WS   /relay    Conversation Relay WebSocket (RFC 6455, hand-rolled)
  POST /chat     text-chat fallback for judges/demo (no telephony)
  GET  /token    Voice JS SDK token stub (501 until promo upgrade)
  GET  /health   liveness + mode
  GET  /         browser_call.html

No Twilio account, number or spend is needed to run this: /chat works
today in fixture mode. Relay protocol handling lives in RelaySession,
transport-agnostic so tests drive it with a fake transport.

Optional deps (NOT required, do not pip install for the core):
websockets/flask would replace the hand-rolled framing/HTTP if the
project later outgrows stdlib; the session logic would not change.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import struct
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs
from xml.sax.saxutils import escape as xml_escape

from fraud import FraudGuard, log_event
from llm_chain import LLMChain
from verdict import get_verdict

GREETING = ("Welcome to the token risk hotline. Say a token name like "
            "Solana, Funny Money, Weird Cat, or Ant, or paste a Solana "
            "token address in the chat. I give a pass, caution, or fail "
            "verdict with the numbers behind it.")
HELP = ("Say a demo token name, Solana, Funny Money, Weird Cat, or Ant, "
        "and I will check it. Say repeat to hear the last verdict again. "
        "Press 1 to repeat, 2 for help, or say goodbye to end.")
GOODBYE = "Thanks for calling. Stay safe out there. Goodbye."
LIMIT = "We have reached the limit for this call. Please call back later. Goodbye."


def split_sentences(text):
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p for p in parts if p]


def text_tokens(text):
    """Stream a reply sentence-by-sentence as Relay text tokens."""
    sentences = split_sentences(text) or [text]
    return [{"type": "text", "token": s + " ", "last": i == len(sentences) - 1}
            for i, s in enumerate(sentences)]


class RelaySession:
    """One call's state machine. handle_message(dict) -> [dict, ...]."""

    def __init__(self, guard=None, llm=None, verdict_fn=get_verdict,
                 clock=time.monotonic):
        self.guard = guard or FraudGuard()
        self.llm = llm if llm is not None else LLMChain()
        self.verdict_fn = verdict_fn
        self.clock = clock
        self.call_sid = None
        self.caller_id = None
        self.custom = {}
        self.turns = 0
        self.started_at = clock()
        self.last_activity = clock()
        self.last_script = None
        self.ended = False
        self.blocked = False

    # -- helpers -----------------------------------------------------
    def _end(self, text):
        self.ended = True
        return text_tokens(text) + [{
            "type": "end",
            "handoffData": json.dumps({"turns": self.turns}),
        }]

    def _check_limits(self):
        exceeded, _reason = self.guard.session_exceeded(
            self.started_at, self.turns, now=self.clock())
        return exceeded

    def _answer(self, text):
        intent = self.llm.extract_intent(text)
        kind = intent["intent"]
        if kind == "check_token":
            result = self.verdict_fn(intent.get("token_query") or text)
            script = result["spoken_script"]
            if not result.get("needs_clarification"):
                script = self.llm.rephrase_verdict(
                    script, result["verdict"].title())
                script += " Say another token name, or say goodbye."
            self.last_script = script
            log_event("verdict", self.caller_id,
                      self.guard.config.hash_salt,
                      verdict=result["verdict"], score=result.get("score"),
                      mode=result.get("mode"))
            return text_tokens(script)
        if kind == "repeat":
            return text_tokens(self.last_script or GREETING)
        if kind == "help":
            return text_tokens(HELP)
        if kind in ("goodbye", "no"):
            return self._end(GOODBYE)
        if kind == "yes":
            return text_tokens(
                "Great. Which token should I check? Say Solana, Funny "
                "Money, Weird Cat, or Ant.")
        return text_tokens(
            "I did not catch that. Say a token name like Solana or "
            "Weird Cat, or say help.")

    # -- Relay protocol ----------------------------------------------
    def handle_message(self, msg):
        if not isinstance(msg, dict):
            return []
        self.last_activity = self.clock()
        mtype = msg.get("type")
        if mtype == "setup":
            self.call_sid = msg.get("callSid")
            self.caller_id = msg.get("from")
            self.custom = msg.get("customParameters") or {}
            ok, _reason = self.guard.check_call(caller_id=self.caller_id)
            if not ok:
                self.blocked = True
                return self._end(
                    "Sorry, this hotline is at capacity right now. "
                    "Please try again later. Goodbye.")
            log_event("call_setup", self.caller_id,
                      self.guard.config.hash_salt)
            return ([{"type": "language", "ttsLanguage": "en-US",
                      "transcriptionLanguage": "en-US"}]
                    + text_tokens(GREETING))
        if self.ended:
            return []
        if mtype == "prompt":
            if not msg.get("last", True):
                return []  # partial transcription; wait for final
            text = msg.get("voicePrompt") or ""
            ok, _reason = self.guard.validate_input(text)
            if not ok:
                return text_tokens(
                    "That was too long for me. Please say just the "
                    "token name, or paste the address in the chat.")
            self.turns += 1
            if self._check_limits():
                return self._end(LIMIT)
            return self._answer(text)
        if mtype == "dtmf":
            digit = str(msg.get("digit") or "")
            self.turns += 1
            if self._check_limits():
                return self._end(LIMIT)
            if digit == "1":
                return text_tokens(self.last_script or GREETING)
            if digit == "2":
                return text_tokens(HELP)
            if digit in ("0", "#"):
                return self._end(GOODBYE)
            return text_tokens("Press 1 to repeat, 2 for help, "
                               "or say a token name.")
        if mtype == "interrupt":
            # Caller barged in; in this synchronous skeleton there is no
            # queued speech to cancel. Record and stay silent.
            log_event("interrupt", self.caller_id,
                      self.guard.config.hash_salt,
                      utterance=bool(msg.get("utteranceUntilInterrupt")))
            return []
        if mtype == "error":
            log_event("relay_error", self.caller_id,
                      self.guard.config.hash_salt,
                      description=str(msg.get("description", ""))[:200])
            return []
        return []  # unknown message types are ignored, never fatal

    def idle_expired(self, now=None):
        now = self.clock() if now is None else now
        return now - self.last_activity > self.guard.config.idle_timeout_seconds


# ---------------------------------------------------------------------
# TwiML + Twilio signature validation
# ---------------------------------------------------------------------

def build_twiml(wss_url, greeting=GREETING):
    """ConversationRelay TwiML. Attribute set kept minimal; verify
    against current Twilio docs at wiring time (untested live)."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<Response><Connect>"
        f'<ConversationRelay url="{xml_escape(wss_url, {chr(34): "&quot;"})}" '
        f'welcomeGreeting="{xml_escape(greeting, {chr(34): "&quot;"})}" '
        'language="en-US" interruptible="true" />'
        "</Connect></Response>"
    )


def validate_twilio_signature(url, params, signature, auth_token):
    """X-Twilio-Signature: HMAC-SHA1(url + sorted k+v), base64.
    Stub-grade but algorithm-correct; exercised in tests."""
    if not auth_token or not signature:
        return False
    payload = url + "".join(k + str(params[k]) for k in sorted(params))
    expected = base64.b64encode(
        hmac.new(auth_token.encode(), payload.encode(),
                 hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected, signature)


# ---------------------------------------------------------------------
# RFC 6455 WebSocket framing (server side, stdlib only)
# ---------------------------------------------------------------------

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 64 * 1024


def ws_accept_key(client_key):
    digest = hashlib.sha1((client_key + _WS_GUID).encode()).digest()
    return base64.b64encode(digest).decode()


def ws_encode_frame(payload, opcode=0x1):
    data = payload.encode() if isinstance(payload, str) else payload
    header = bytearray([0x80 | opcode])
    if len(data) < 126:
        header.append(len(data))
    elif len(data) < 65536:
        header.append(126)
        header += struct.pack(">H", len(data))
    else:
        header.append(127)
        header += struct.pack(">Q", len(data))
    return bytes(header) + data


def ws_decode_frame(buffer):
    """Decode one client frame from buffer.

    Returns (opcode, payload_bytes, bytes_consumed) or None if the
    buffer does not yet hold a complete frame."""
    if len(buffer) < 2:
        return None
    b0, b1 = buffer[0], buffer[1]
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    offset = 2
    if length == 126:
        if len(buffer) < offset + 2:
            return None
        length = struct.unpack(">H", buffer[offset:offset + 2])[0]
        offset += 2
    elif length == 127:
        if len(buffer) < offset + 8:
            return None
        length = struct.unpack(">Q", buffer[offset:offset + 8])[0]
        offset += 8
    if length > MAX_FRAME_BYTES:
        raise ValueError("frame too large")
    mask = None
    if masked:
        if len(buffer) < offset + 4:
            return None
        mask = buffer[offset:offset + 4]
        offset += 4
    if len(buffer) < offset + length:
        return None
    payload = bytearray(buffer[offset:offset + length])
    if mask:
        for i in range(length):
            payload[i] ^= mask[i % 4]
    return opcode, bytes(payload), offset + length


# ---------------------------------------------------------------------
# HTTP + WebSocket server (same port)
# ---------------------------------------------------------------------

class HotlineServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler, guard=None, llm=None):
        super().__init__(address, handler)
        self.guard = guard or FraudGuard()
        self.llm = llm if llm is not None else LLMChain()
        self.chat_sessions = {}
        self.chat_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "TokenHotline/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep stdout clean; JSON logs only
        pass

    # -- plumbing ----------------------------------------------------
    def _send(self, code, body, content_type="application/json"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > 64 * 1024:
            return b""
        return self.rfile.read(length) if length else b""

    # -- routes --------------------------------------------------------
    def do_GET(self):
        if self.path == "/health":
            mode = "live" if os.environ.get("COINGECKO_API_KEY") else "fixture"
            self._send(200, json.dumps(
                {"status": "ok", "verdict_mode": mode,
                 "llm_providers": [p["name"] for p in self.server.llm.providers]}))
        elif self.path in ("/", "/browser_call.html"):
            page = Path(__file__).with_name("browser_call.html")
            if page.exists():
                self._send(200, page.read_text(), "text/html; charset=utf-8")
            else:
                self._send(404, json.dumps({"error": "page not found"}))
        elif self.path == "/token":
            # Voice JS SDK access-token stub. Real tokens need a Twilio
            # API key/secret + TwiML App, which need the promo upgrade.
            self._send(501, json.dumps({
                "error": "not_configured",
                "detail": "Browser calling needs TWILIO_API_KEY, "
                          "TWILIO_API_SECRET and TWILIO_TWIML_APP_SID "
                          "after the promo upgrade. Use /chat meanwhile."}))
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def do_POST(self):
        if self.path == "/twiml":
            self._handle_twiml()
        elif self.path == "/chat":
            self._handle_chat()
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def _handle_twiml(self):
        raw = self._read_body().decode("utf-8", "replace")
        params = {k: v[0] for k, v in parse_qs(raw).items()}
        auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        if auth_token:
            public_url = os.environ.get(
                "HOTLINE_PUBLIC_URL", "").rstrip("/") + "/twiml"
            if not validate_twilio_signature(
                    public_url, params,
                    self.headers.get("X-Twilio-Signature", ""), auth_token):
                self._send(403, json.dumps({"error": "bad signature"}))
                return
        wss_url = os.environ.get("HOTLINE_WSS_URL", "")
        if not wss_url:
            host = self.headers.get("Host", "localhost")
            wss_url = f"wss://{host}/relay"
        self._send(200, build_twiml(wss_url), "text/xml; charset=utf-8")

    def _handle_chat(self):
        try:
            payload = json.loads(self._read_body() or b"{}")
        except ValueError:
            self._send(400, json.dumps({"error": "invalid json"}))
            return
        message = str(payload.get("message") or "")
        session_id = str(payload.get("session_id") or uuid.uuid4().hex)
        guard = self.server.guard
        with self.server.chat_lock:
            session = self.server.chat_sessions.get(session_id)
            if session is None or session.idle_expired():
                ok, reason = guard.check_call(
                    caller_id="chat:" + session_id,
                    ip=self.client_address[0])
                if not ok:
                    self._send(429, json.dumps(
                        {"error": reason,
                         "reply": "This hotline is at capacity right now. "
                                  "Please try again later."}))
                    return
                session = RelaySession(guard=guard, llm=self.server.llm)
                session.caller_id = "chat:" + session_id
                self.server.chat_sessions[session_id] = session
                # Reuse the Relay greeting path without double-counting:
                session.last_script = GREETING
        ok, _reason = guard.validate_input(message)
        if not ok:
            self._send(400, json.dumps(
                {"error": "input_too_long", "session_id": session_id,
                 "reply": "That was too long. Say a token name or paste "
                          "one Solana address."}))
            return
        session.turns += 1
        session.last_activity = session.clock()
        if session._check_limits():
            reply = LIMIT
        else:
            outgoing = session._answer(message)
            reply = "".join(m.get("token", "") for m in outgoing
                            if m.get("type") == "text").strip()
        self._send(200, json.dumps({"session_id": session_id, "reply": reply}))

    # -- WebSocket upgrade ---------------------------------------------
    def do_GET_ws(self):  # pragma: no cover - live socket path, untested
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key:
            self._send(400, json.dumps({"error": "missing websocket key"}))
            return
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept_key(key))
        self.end_headers()
        self.close_connection = True
        session = RelaySession(guard=self.server.guard, llm=self.server.llm)
        self.connection.settimeout(
            self.server.guard.config.idle_timeout_seconds)
        buffer = b""
        fragments = b""
        try:
            while not session.ended:
                chunk = self.connection.recv(4096)
                if not chunk:
                    break
                buffer += chunk
                while True:
                    frame = ws_decode_frame(buffer)
                    if frame is None:
                        break
                    opcode, payload, consumed = frame
                    buffer = buffer[consumed:]
                    if opcode == 0x8:  # close
                        self.connection.sendall(ws_encode_frame(b"", 0x8))
                        return
                    if opcode == 0x9:  # ping -> pong
                        self.connection.sendall(ws_encode_frame(payload, 0xA))
                        continue
                    if opcode in (0x1, 0x0):
                        fragments += payload
                        # FIN bit check is simplified: Relay sends whole
                        # JSON messages; treat each text frame as one.
                        try:
                            msg = json.loads(fragments.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            fragments = b""
                            continue
                        fragments = b""
                        for out in session.handle_message(msg):
                            self.connection.sendall(
                                ws_encode_frame(json.dumps(out)))
        except (socket.timeout, ConnectionError, ValueError):
            log_event("ws_closed", session.caller_id,
                      self.server.guard.config.hash_salt)


_plain_get = Handler.do_GET


def _dispatch_get(self):
    if (self.headers.get("Upgrade", "").lower() == "websocket"
            and self.path == "/relay"):
        Handler.do_GET_ws(self)
    else:
        _plain_get(self)


Handler.do_GET = _dispatch_get


def main():
    host = os.environ.get("HOTLINE_HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server = HotlineServer((host, port), Handler)
    print(f"token hotline on http://{host}:{port} "
          f"(chat at /, health at /health, relay ws at /relay)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
