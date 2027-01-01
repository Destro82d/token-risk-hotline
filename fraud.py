#!/usr/bin/env python3
"""Fraud / abuse controls for the hotline. Stdlib only.

Defence in depth for a public phone number + browser door:
per-caller and per-IP rate limits, a daily usage cap (the promo
credit is finite), turn/duration caps, input length caps, blocked
(premium-rate) prefixes, and structured JSON logs that carry only a
hashed caller id — never the raw number, never secrets.
"""
import hashlib
import json
import logging
import os
import threading
import time
from collections import defaultdict, deque
from datetime import date

logger = logging.getLogger("hotline")


def _env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


class FraudConfig:
    def __init__(self, environ=None):
        env = environ if environ is not None else os.environ
        def _int(name, default):
            try:
                return int(env.get(name, "") or default)
            except ValueError:
                return default
        self.max_turns = _int("HOTLINE_MAX_TURNS", 12)
        self.max_call_seconds = _int("HOTLINE_MAX_CALL_SECONDS", 300)
        self.idle_timeout_seconds = _int("HOTLINE_IDLE_TIMEOUT_SECONDS", 45)
        self.max_input_chars = _int("HOTLINE_MAX_INPUT_CHARS", 500)
        self.calls_per_number_per_hour = _int("HOTLINE_CALLS_PER_NUMBER_PER_HOUR", 6)
        self.calls_per_ip_per_hour = _int("HOTLINE_CALLS_PER_IP_PER_HOUR", 30)
        self.daily_call_cap = _int("HOTLINE_DAILY_CALL_CAP", 200)
        # Text chat is the $0 judging fallback: it gets its own, much
        # larger daily cap so chat traffic can never drain the phone
        # call cap that protects promo credit (Jan 1 Adaption review).
        self.chat_daily_cap = _int("HOTLINE_CHAT_DAILY_CAP", 500)
        # Premium-rate / high-cost prefixes, comma-separated, E.164-ish.
        # Override with HOTLINE_BLOCKED_PREFIXES (empty string = block none
        # only if explicitly set to "none").
        raw = env.get("HOTLINE_BLOCKED_PREFIXES", "+1900,+1976,+449,+882,+979")
        self.blocked_prefixes = () if raw.strip().lower() == "none" else tuple(
            p.strip() for p in raw.split(",") if p.strip())
        self.hash_salt = env.get("HOTLINE_LOG_HASH_SALT", "hotline")


def hash_caller(caller_id, salt="hotline"):
    """Stable truncated hash for logs/rate-limit keys. Not reversible
    in practice for log sharing; raw numbers never reach the log."""
    if not caller_id:
        return "anonymous"
    digest = hashlib.sha256(f"{salt}:{caller_id}".encode()).hexdigest()
    return digest[:16]


def log_event(event, caller_id=None, salt="hotline", **fields):
    record = {"event": event, "caller": hash_caller(caller_id, salt)}
    for key, value in fields.items():
        if key.lower() in ("token", "api_key", "auth_token", "password",
                           "secret", "from", "caller_id", "phone"):
            continue  # never log secrets or raw PII
        record[key] = value
    logger.info(json.dumps(record, default=str))
    return record


class RateLimiter:
    """Sliding-window limiter, injectable clock for tests."""

    def __init__(self, limit, window_seconds=3600, clock=time.monotonic):
        self.limit = limit
        self.window = window_seconds
        self.clock = clock
        self._hits = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key):
        if self.limit <= 0:
            return False
        now = self.clock()
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= now - self.window:
                bucket.popleft()
            if len(bucket) >= self.limit:
                return False
            bucket.append(now)
            return True


class DailyUsageCounter:
    """Hard daily cap so a viral/abused number cannot drain credit."""

    def __init__(self, cap, today=date.today):
        self.cap = cap
        self.today = today
        self._day = None
        self._count = 0
        self._lock = threading.Lock()

    def try_consume(self):
        with self._lock:
            today = self.today()
            if today != self._day:
                self._day, self._count = today, 0
            if self._count >= self.cap:
                return False
            self._count += 1
            return True

    @property
    def count(self):
        return self._count


class FraudGuard:
    def __init__(self, config=None, clock=time.monotonic):
        self.config = config or FraudConfig()
        self.clock = clock
        self._by_number = RateLimiter(
            self.config.calls_per_number_per_hour, clock=clock)
        self._by_ip = RateLimiter(
            self.config.calls_per_ip_per_hour, clock=clock)
        self.daily = DailyUsageCounter(self.config.daily_call_cap)
        self.chat_daily = DailyUsageCounter(self.config.chat_daily_cap)

    def check_call(self, caller_id=None, ip=None, channel="call"):
        """Gate a new call/chat session. Returns (ok, reason).

        channel="chat" counts against the separate chat daily cap,
        never the phone-call cap."""
        cfg = self.config
        if caller_id:
            normalised = caller_id.replace(" ", "").replace("-", "")
            for prefix in cfg.blocked_prefixes:
                if normalised.startswith(prefix):
                    log_event("call_blocked_prefix", caller_id, cfg.hash_salt)
                    return False, "blocked_prefix"
            if not self._by_number.allow(
                    "num:" + hash_caller(caller_id, cfg.hash_salt)):
                log_event("call_rate_limited_number", caller_id, cfg.hash_salt)
                return False, "rate_limited_number"
        if ip and not self._by_ip.allow("ip:" + ip):
            log_event("call_rate_limited_ip", caller_id, cfg.hash_salt)
            return False, "rate_limited_ip"
        counter = self.chat_daily if channel == "chat" else self.daily
        cap = cfg.chat_daily_cap if channel == "chat" else cfg.daily_call_cap
        if not counter.try_consume():
            log_event("call_daily_cap", caller_id, cfg.hash_salt,
                      cap=cap, channel=channel)
            return False, "daily_cap"
        return True, "ok"

    def validate_input(self, text):
        """Cap caller input length; reject empty/binary junk."""
        if text is None:
            return False, "empty"
        if len(text) > self.config.max_input_chars:
            return False, "too_long"
        if "\x00" in text:
            return False, "binary"
        return True, "ok"

    def session_exceeded(self, started_at, turns, now=None):
        """Turn cap or max call duration reached?"""
        now = self.clock() if now is None else now
        if turns > self.config.max_turns:
            return True, "turn_cap"
        if now - started_at > self.config.max_call_seconds:
            return True, "duration_cap"
        return False, "ok"
