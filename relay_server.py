#!/usr/bin/env python3
"""Twilio Conversation Relay server skeleton. Python stdlib only.

One port serves:
  POST /twiml    ConversationRelay TwiML (wss URL from env)
  WS   /relay    Conversation Relay WebSocket (RFC 6455, hand-rolled)
  POST /chat     text-chat fallback for judges/demo (no telephony)
  GET  /token    Voice JS SDK access token (HS256 JWT, 1h TTL)
  GET  /health   liveness + mode
  GET  /         browser_call.html

No Twilio account, number or spend is needed to run this: /chat works
today in fixture mode; /token mints browser-call tokens only when the
TWILIO_* browser-call env vars are set (501 otherwise). Relay protocol
handling lives in RelaySession,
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
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape as xml_escape

from fraud import FraudGuard, RateLimiter, log_event
from llm_chain import LLMChain, parse_intent_rule
from verdict import (cache_stats, configured_data_mode,
                     display_name_for, get_verdict, warm_cache)

GREETING = ("Welcome to the Token Risk Hotline. Say, check Weird Cat, "
            "or name any Solana token, and I will give you a pass, "
            "caution, or fail verdict with the numbers behind it. "
            "Say help anytime.")
HELP = ("Try saying, check Solana, check Funny Money, check Weird Cat, "
        "or check Ant. After a verdict, say exit quote to hear what "
        "selling about five hundred dollars would cost you in price "
        "impact, or say watch it and I will flag a verdict change on "
        "this call. Say repeat to hear the last verdict again, press 1 "
        "to repeat, 2 for help, or say goodbye to end.")
GOODBYE = ("Thanks for calling the Token Risk Hotline. Check before "
           "you ape. Goodbye.")
LIMIT = "We have reached the limit for this call. Please call back later. Goodbye."
# Spoken while a live verdict fetches, so the caller never sits in
# silence. Filler announces the token name, so a mishearing can be
# interrupted before the verdict lands.
PROGRESS = "Still checking the liquidity and holders. One moment."
# Recognition hints for Conversation Relay STT (en-US kept): demo
# names, verdict words, and control phrases bias transcription.
HINTS = ("check, token, Solana, Funny Money, Weird Cat, Ant, "
         "pass, caution, fail, liquidity, holders, repeat, help, "
         "goodbye, yes, no, exit quote, sell, watch it, watchlist, "
         "what am I watching, stop watching, keep an eye on it, "
         "dump it, keep tabs on it, follow it, clear my watchlist, "
         "delete it")


def split_sentences(text):
    parts = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    return [p for p in parts if p]


def text_tokens(text):
    """Stream a reply sentence-by-sentence as Relay text tokens."""
    sentences = split_sentences(text) or [text]
    # interruptible/preemptible per token: caller speech (or the next
    # turn's tokens) stops this playback immediately.
    return [{"type": "text", "token": s + " ",
             "last": i == len(sentences) - 1,
             "interruptible": True, "preemptible": True}
            for i, s in enumerate(sentences)]


class RelaySession:
    """One call's state machine. handle_message(dict) -> [dict, ...]."""

    def __init__(self, guard=None, llm=None, verdict_fn=get_verdict,
                 clock=time.monotonic, emit=None):
        self.guard = guard or FraudGuard()
        self.llm = llm if llm is not None else LLMChain()
        self.verdict_fn = verdict_fn
        self.clock = clock
        # emit(list_of_relay_messages): immediate-send callback for
        # filler/progress speech during a slow verdict fetch. None in
        # chat/tests, where filler is prepended to the reply instead.
        self.emit = emit
        self.call_sid = None
        self.caller_id = None
        self.custom = {}
        self.turns = 0
        self.started_at = clock()
        self.last_activity = clock()
        self.last_script = None
        self.last_meta = {}
        self.pending_candidate = None
        self.watchlist = []  # [{name, verdict, score}] this call only
        self.last_result = None
        self.unknown_streak = 0
        self.ended = False
        self.blocked = False
        # Speech generation: bumped on interrupt / new prompt. Any
        # reply still being generated for an older generation is
        # dropped instead of spoken over the caller (barge-in fix).
        self.speech_generation = 0
        self._gen_lock = threading.Lock()
        # Serializes _answer per session: concurrent chat POSTs or
        # relay worker threads must not interleave session state.
        # RLock because the chat handler holds it across turn
        # counting plus _answer. Interrupt handling does not take
        # this lock, so barge-in stays responsive during a fetch.
        self._answer_lock = threading.RLock()
        self._last_prompt = (None, 0.0)

    def _bump_generation(self):
        with self._gen_lock:
            self.speech_generation += 1
            return self.speech_generation

    def _generation_current(self, gen):
        with self._gen_lock:
            return gen == self.speech_generation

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

    def _check_token(self, query):
        """Verdict with spoken filler first: caller hears progress
        immediately, plus a still-checking line if the fetch runs
        long. Filler is never part of the repeatable verdict script."""
        gen = self.speech_generation
        name = display_name_for(query)
        filler = (f"Checking {name} now. " if name
                  else "Checking that token now. ")
        prefix = []
        progress_timer = None
        if self.emit is not None:
            self.emit([{"type": "text", "token": filler, "last": False, "interruptible": True, "preemptible": True}])

            def _progress():
                if not self._generation_current(gen):
                    return
                try:
                    self.emit([{"type": "text", "token": PROGRESS + " ",
                                "last": False, "interruptible": True,
                                "preemptible": True}])
                except Exception:
                    pass
            progress_timer = threading.Timer(3.5, _progress)
            progress_timer.daemon = True
            progress_timer.start()
        else:
            prefix = [{"type": "text", "token": filler, "last": False, "interruptible": True, "preemptible": True}]
        try:
            result = self.verdict_fn(query)
        finally:
            if progress_timer is not None:
                progress_timer.cancel()
        if not self._generation_current(gen):
            # Caller barged in during the fetch: drop the stale
            # verdict entirely, never repeat it over them.
            log_event("verdict_suppressed_interrupt", self.caller_id,
                      self.guard.config.hash_salt)
            return []
        self.last_meta = {"cached": result.get("cached"),
                          "latency_ms": result.get("latency_ms"),
                          "verdict": result.get("verdict")}
        # Medium-confidence fuzzy match: confirm, never guess.
        candidate = result.get("candidate")
        if result.get("needs_clarification") and candidate:
            self.pending_candidate = candidate
            script = (f"Did you mean {candidate['name']}? "
                      "Say yes to check it, or say another token name.")
            self.last_script = script
            return prefix + text_tokens(script)
        script = result["spoken_script"]
        if not result.get("needs_clarification"):
            self.last_result = result
            # Watch alert: a watched token whose verdict flipped since
            # it was added is announced before the fresh verdict.
            for entry in self.watchlist:
                if self._same_token(entry, result):
                    if entry["verdict"] != result["verdict"]:
                        script = (f"Alert. {entry['name']} changed from "
                                  f"{entry['verdict'].title()} to "
                                  f"{result['verdict'].title()}. " + script)
                    entry["verdict"] = result["verdict"]
                    entry["score"] = result.get("score")
            self.unknown_streak = 0
            script = self.llm.rephrase_verdict(
                script, result["verdict"].title())
            script += " Say another token name, or say goodbye."
        self.last_script = script
        log_event("verdict", self.caller_id,
                  self.guard.config.hash_salt,
                  verdict=result["verdict"], score=result.get("score"),
                  mode=result.get("mode"), cached=result.get("cached"),
                  latency_ms=result.get("latency_ms"))
        return prefix + text_tokens(script)

    # Words that carry no token name in an act request. If stripping
    # them leaves nothing, the caller named no token ("watch it",
    # "exit quote please", "how much would I lose if I sold") and the
    # last checked token is the honest referent. Any leftover word is
    # a name attempt we failed to resolve ("exit quote for
    # BananaCoin", "watch Solana and Weird Cat"): clarify, never
    # silently act on the last token instead (Dec 27 act-guard pass;
    # live before-fix, BananaCoin quoted/watched Weird Cat).
    _ACT_FILLER = frozenset(
        "exit quote sell sold selling cash out get of watch watching "
        "watchlist list add put keep an eye on track tracking monitor "
        "monitoring alert me stop unwatch remove take off drop from "
        "dump tabs follow following unfollow clear delete all "
        "my it that this them those please what if i how much would "
        "lose cost for to a the can you do does happen happens when "
        "need want like price tell give and or in is are was were be "
        "dollars dollar five hundred again now changes change".split())

    @classmethod
    def _is_bare_act_reference(cls, query):
        words = re.sub(r"[^a-z0-9 ]+", " ", (query or "").lower()).split()
        return all(w in cls._ACT_FILLER or w.isdigit() for w in words)

    def _resolve_for_action(self, query):
        """Verdict for an act-layer request, or (None, clarification)."""
        result = self.verdict_fn(query)
        if result.get("needs_clarification"):
            # Bare reference with no name: use last checked token.
            if self.last_result is not None and \
                    self._is_bare_act_reference(query):
                return self.last_result, None
            candidate = result.get("candidate")
            if candidate:
                return None, (
                    "I could not identify that token, and I will not "
                    f"guess. Did you mean {candidate['name']}? Say, "
                    f"check {candidate['name']}, first, then ask again.")
            return None, result["spoken_script"]
        self.last_result = result
        return result, None

    @staticmethod
    def _same_token(entry, result):
        """Watchlist identity by mint address when both sides have
        one (live names can vary for the same token, e.g. Solana vs
        Wrapped SOL); name match is the fallback."""
        entry_addr = entry.get("token_address")
        result_addr = result.get("token_address")
        if entry_addr and result_addr:
            return entry_addr == result_addr
        return entry.get("name") == result.get("name")

    @staticmethod
    def _data_source(result):
        """'captured' / 'live' / 'unknown' for a verdict result.

        The verdict script labels captured demo data, but the act
        layer must too (Dec 31 pass 11): before this, a fixture exit
        quote claimed "current liquidity" and watch said "right
        now" on captured numbers — exactly the February-judging
        fallback path. Unknown mode (fake results in tests) gets
        neutral wording, never a live claim."""
        mode = result.get("data_mode") or result.get("mode") or ""
        if mode in ("fixture", "fixture-fallback"):
            return "captured"
        if mode.startswith("live"):
            return "live"
        return "unknown"

    def _exit_quote(self, query):
        result, clarify = self._resolve_for_action(query)
        if result is None:
            self.last_script = clarify
            return text_tokens(clarify)
        name = result.get("name") or "That token"
        impact = (result.get("numbers") or {}).get("exit_impact_500_pct")
        if impact is None:
            script = (f"I cannot quote an exit for {name} right now. "
                      "The liquidity data needed for an honest estimate "
                      "is missing, and I will not guess. This is a risk "
                      "screen, not financial advice.")
        else:
            spoken_impact = ("less than a tenth of one percent"
                             if impact < 0.1 else
                             f"about {impact:.1f} percent")
            verdict_word = result["verdict"].title()
            source = self._data_source(result)
            estimate_from = (
                "captured demo data, not live numbers"
                if source == "captured" else
                "current liquidity" if source == "live" else
                "the liquidity in the last check")
            script = (f"Exit quote for {name}. Selling about five "
                      f"hundred dollars worth would move the price "
                      f"{spoken_impact} against you, before fees. "
                      f"The verdict is still {verdict_word}, "
                      f"{result.get('score')} out of 100. That is an "
                      f"estimate from {estimate_from}, not a trade. "
                      "This is a risk screen, not financial advice.")
        self.last_script = script
        log_event("exit_quote", self.caller_id,
                  self.guard.config.hash_salt,
                  verdict=result["verdict"], impact_500_pct=impact)
        return text_tokens(script)

    def _watch(self, query):
        result, clarify = self._resolve_for_action(query)
        if result is None:
            self.last_script = clarify
            return text_tokens(clarify)
        name = result.get("name") or "That token"
        existing = [e for e in self.watchlist
                    if self._same_token(e, result)]
        if existing:
            existing[0]["verdict"] = result["verdict"]
            existing[0]["score"] = result.get("score")
        elif len(self.watchlist) >= 5:
            script = ("Your watchlist on this call is full at five "
                      "tokens. Say, stop watching, plus a name, to "
                      "make room.")
            self.last_script = script
            return text_tokens(script)
        else:
            self.watchlist.append(
                {"name": name, "verdict": result["verdict"],
                 "score": result.get("score"),
                 "token_address": result.get("token_address")})
        source = self._data_source(result)
        when = ("in the captured demo data, not live numbers"
                if source == "captured" else
                "right now" if source == "live" else
                "in the last check")
        script = (f"Watching {name}. It is {result['verdict'].title()} "
                  f"at {result.get('score')} out of 100 {when}. "
                  "Ask me to check it again on this call and I will "
                  "flag it first if the verdict has changed. Say, "
                  "what am I watching, anytime.")
        self.last_script = script
        log_event("watch", self.caller_id, self.guard.config.hash_salt,
                  verdict=result["verdict"])
        return text_tokens(script)

    def _watchlist(self):
        if not self.watchlist:
            script = ("You are not watching anything on this call yet. "
                      "Check a token, then say, watch it.")
        else:
            items = ", ".join(
                f"{e['name']}, {e['verdict'].title()} at {e['score']}"
                for e in self.watchlist)
            script = f"On this call you are watching: {items}."
        self.last_script = script
        return text_tokens(script)

    def _unwatch(self, query):
        result, clarify = self._resolve_for_action(query)
        if result is None:
            # Named an unresolvable token: remove nothing, clarify.
            self.last_script = clarify
            return text_tokens(clarify)
        name = result.get("name")
        before = len(self.watchlist)
        self.watchlist = [e for e in self.watchlist
                          if not self._same_token(e, result)]
        if len(self.watchlist) < before:
            script = f"Stopped watching {name}."
        else:
            script = ("That token is not on your watchlist on this "
                      "call. Say, what am I watching, to hear the list.")
        self.last_script = script
        return text_tokens(script)

    def _clear_watchlist(self):
        count = len(self.watchlist)
        self.watchlist = []
        if count:
            script = (f"Cleared your watchlist on this call. "
                      f"{count} token{'s' if count != 1 else ''} removed.")
        else:
            script = ("Your watchlist on this call is already empty. "
                      "Check a token, then say, watch it.")
        self.last_script = script
        log_event("clear_watchlist", self.caller_id,
                  self.guard.config.hash_salt, removed=count)
        return text_tokens(script)

    def _answer(self, text):
        with self._answer_lock:
            return self._answer_inner(text)

    def _answer_inner(self, text):
        self.last_meta = {}
        if not (text or "").strip():
            return text_tokens(
                "I did not hear anything. Say, check Weird Cat, or "
                "say help.")
        intent = self.llm.extract_intent(text)
        kind = intent["intent"]
        # Confirmation flow for a medium-confidence mishearing.
        if self.pending_candidate and kind in ("yes", "no"):
            candidate = self.pending_candidate
            self.pending_candidate = None
            if kind == "yes":
                return self._check_token(candidate["alias"])
            return text_tokens(
                "No problem. Say a token name like Solana, Funny "
                "Money, Weird Cat, or Ant.")
        if self.pending_candidate and kind == "unknown":
            # Ambiguous reply ("yeah nah", noise): keep the candidate
            # and ask again instead of guessing or dropping it.
            return text_tokens(
                f"Was that yes or no? Did you mean "
                f"{self.pending_candidate['name']}?")
        if self.pending_candidate:
            # Any definite new request supersedes a stale candidate,
            # so a later "yes" cannot check a token from turns ago.
            self.pending_candidate = None
        compound = self._compound_clauses(text)
        if compound is not None:
            return self._answer_compound(compound)
        return self._dispatch(kind, intent, text)

    # Compound asks (Jan 2 pass 15): before this, one intent won and
    # the rest of the sentence was silently dropped — "check Weird
    # Cat and watch it" only watched (no verdict spoken), "exit
    # quote for Weird Cat and watch it" never watched, "watch Weird
    # Cat and check Solana" clarified instead of doing either.
    # Now "and"/"then" clauses that each parse to an actionable
    # intent run in spoken order on the same session state, so a
    # bare "watch it" / "exit quote" after a check acts on the token
    # just checked. Any clause that does not parse cleanly (a
    # negation, an except-scope, noise) falls back to whole-
    # utterance handling, so every existing guard still decides.
    _COMPOUND_INTENTS = frozenset(
        ("check_token", "exit_quote", "watch_token", "unwatch",
         "clear_watchlist", "watchlist"))
    _COMPOUND_FINAL = frozenset(("help", "goodbye"))

    def _compound_clauses(self, text):
        parts = [p.strip(" ,.;") for p in re.split(
            r"\s+(?:and then|then|and)\s+", (text or "").strip(),
            flags=re.IGNORECASE)]
        parts = [p for p in parts if p]
        if len(parts) < 2:
            return None
        clauses = []
        for i, part in enumerate(parts):
            intent = parse_intent_rule(part)
            kind = intent["intent"]
            if kind in self._COMPOUND_FINAL and i == len(parts) - 1:
                clauses.append((kind, intent, part))
                continue
            if kind not in self._COMPOUND_INTENTS:
                return None
            # Bare name after an act verb inherits it: "watch Solana
            # and Weird Cat" watches both, it does not check the
            # second. An explicit "check" in the clause keeps check.
            if kind == "check_token" and clauses and \
                    clauses[-1][0] in ("watch_token", "exit_quote",
                                       "unwatch") and not re.search(
                        r"\b(check|about|token|coin)\b", part.lower()):
                kind = clauses[-1][0]
                intent = {"intent": kind, "token_query": part,
                          "source": "rule"}
            clauses.append((kind, intent, part))
        return clauses

    def _answer_compound(self, clauses):
        if len(clauses) > 3:
            script = ("That is a lot in one breath. Ask me for up to "
                      "three things at a time, like, check Weird Cat "
                      "and watch it.")
            self.last_script = script
            return text_tokens(script)
        self.unknown_streak = 0
        spoken_parts = []
        ending = []
        for i, (kind, intent, part) in enumerate(clauses):
            if kind == "goodbye":
                # _end also tokenizes GOODBYE; keep only its end
                # message, the words join spoken_parts once below.
                ending = [m for m in self._end(GOODBYE)
                          if m.get("type") == "end"]
                spoken_parts.append(GOODBYE)
                continue
            outgoing = self._dispatch(kind, intent, part)
            spoken = "".join(m.get("token", "") for m in outgoing
                             if m.get("type") == "text").strip()
            if i < len(clauses) - 1:
                # No "say another token" prompt mid-compound.
                spoken = spoken.replace(
                    " Say another token name, or say goodbye.", "")
            if spoken:
                spoken_parts.append(spoken)
        combined = " ".join(spoken_parts)
        # Repeat should replay the answers, not the filler.
        self.last_script = re.sub(
            r"Checking (?:[^.]+ now|that token now)\. ", "", combined)
        return text_tokens(combined) + ending

    def _dispatch(self, kind, intent, text):
        if kind == "exit_quote":
            self.pending_candidate = None
            return self._exit_quote(intent.get("token_query") or text)
        if kind == "watch_token":
            self.pending_candidate = None
            return self._watch(intent.get("token_query") or text)
        if kind == "watchlist":
            return self._watchlist()
        if kind == "unwatch":
            return self._unwatch(intent.get("token_query") or text)
        if kind == "clear_watchlist":
            return self._clear_watchlist()
        if kind == "check_token":
            self.pending_candidate = None
            return self._check_token(intent.get("token_query") or text)
        if kind == "repeat":
            return text_tokens(self.last_script or GREETING)
        if kind == "help":
            self.unknown_streak = 0
            return text_tokens(HELP)
        if kind in ("goodbye", "no"):
            return self._end(GOODBYE)
        if kind == "yes":
            return text_tokens(
                "Great. Which token should I check? Say Solana, Funny "
                "Money, Weird Cat, or Ant.")
        self.unknown_streak += 1
        if self.unknown_streak >= 2:
            self.unknown_streak = 0
            return text_tokens(
                "Let me make it easy. " + HELP)
        return text_tokens(
            "I did not catch that. Say, check Weird Cat, or say help.")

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
            # No greeting here: the TwiML welcomeGreeting already
            # speaks it; repeating it would double-greet every call.
            return [{"type": "language", "ttsLanguage": "en-US",
                     "transcriptionLanguage": "en-US"}]
        if self.ended:
            return []
        if mtype == "prompt":
            if not msg.get("last", True):
                # Partial transcription while agent speaks = barge-in:
                # cancel pending speech generation immediately.
                if (msg.get("voicePrompt") or "").strip():
                    self._bump_generation()
                return []
            text = msg.get("voicePrompt") or ""
            self._last_prompt = (text, self.clock())
            self._bump_generation()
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
            self._bump_generation()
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
            # Caller barged in: cancel any in-flight generation so
            # its tokens are never sent after this point.
            self._bump_generation()
            log_event("interrupt", self.caller_id,
                      self.guard.config.hash_salt,
                      utterance=bool(msg.get("utteranceUntilInterrupt")))
            return []
        if mtype == "error":
            log_event("relay_error", self.caller_id,
                      self.guard.config.hash_salt,
                      description=str(msg.get("description", ""))[:200])
            # Recover out loud once instead of dead air.
            return text_tokens(
                "Sorry, I hit a snag there. Say a token name like "
                "Weird Cat, and I will check it.")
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
        f'language="en-US" hints="{xml_escape(HINTS)}" '
        # interruptible values are none|dtmf|speech|any ("true" is
        # invalid and silently disables barge-in — the Dec 23 bug).
        'interruptible="any" welcomeGreetingInterruptible="any" '
        'interruptSensitivity="high" preemptible="true" '
        'reportInputDuringAgentSpeech="any" dtmfDetection="true" '
        'partialPrompts="true" echoPromptFiltering="true" '
        'ignoreBackchannel="true" />'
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
# Browser-call access tokens (Twilio Voice JS SDK)
# ---------------------------------------------------------------------

TOKEN_TTL_SECONDS = 3600
TOKEN_ENV_VARS = ("TWILIO_ACCOUNT_SID", "TWILIO_API_KEY_SID",
                  "TWILIO_API_KEY_SECRET", "TWILIO_TWIML_APP_SID")


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def mint_voice_token(environ=None, identity=None, now=None):
    """Mint a Twilio Voice access-token JWT (HS256, stdlib only).

    Header/payload shape per Twilio Access Token docs: cty
    "twilio-fpa;v=1", iss = API key SID, sub = account SID,
    jti = "<api_key_sid>-<issued_at>", grants.identity plus
    grants.voice incoming allow + outgoing application_sid.
    Signed with the API key secret (never the auth token).
    Returns (jwt, identity, ttl). Raises KeyError listing missing
    env vars. Identity is random per session, alphanumeric +
    underscore only (Voice identity charset)."""
    env = environ if environ is not None else os.environ
    missing = [name for name in TOKEN_ENV_VARS if not env.get(name)]
    if missing:
        raise KeyError(",".join(missing))
    issued = int(now if now is not None else time.time())
    identity = identity or ("caller_" + uuid.uuid4().hex[:16])
    header = {"typ": "JWT", "alg": "HS256", "cty": "twilio-fpa;v=1"}
    payload = {
        "jti": f"{env['TWILIO_API_KEY_SID']}-{issued}",
        "iss": env["TWILIO_API_KEY_SID"],
        "sub": env["TWILIO_ACCOUNT_SID"],
        "iat": issued,
        "exp": issued + TOKEN_TTL_SECONDS,
        "grants": {
            "identity": identity,
            "voice": {
                "incoming": {"allow": True},
                "outgoing": {
                    "application_sid": env["TWILIO_TWIML_APP_SID"]},
            },
        },
    }
    signing_input = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode())
        for part in (header, payload))
    signature = hmac.new(env["TWILIO_API_KEY_SECRET"].encode(),
                         signing_input.encode(), hashlib.sha256).digest()
    return signing_input + "." + _b64url(signature), identity, TOKEN_TTL_SECONDS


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
    decoded = ws_decode_frame_full(buffer)
    if decoded is None:
        return None
    _fin, opcode, payload, consumed = decoded
    return opcode, payload, consumed


def ws_decode_frame_full(buffer):
    """Like ws_decode_frame, plus the FIN bit so fragmented
    messages can be reassembled instead of parsed in pieces.
    Returns (fin, opcode, payload_bytes, bytes_consumed) or None."""
    if len(buffer) < 2:
        return None
    b0, b1 = buffer[0], buffer[1]
    fin = bool(b0 & 0x80)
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
    return fin, opcode, bytes(payload), offset + length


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
        try:
            token_limit = int(os.environ.get(
                "HOTLINE_TOKEN_PER_IP_PER_HOUR", "") or 20)
        except ValueError:
            token_limit = 20
        self.token_limiter = RateLimiter(token_limit, window_seconds=3600)


class Handler(BaseHTTPRequestHandler):
    server_version = "TokenHotline/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep stdout clean; JSON logs only
        pass

    # -- plumbing ----------------------------------------------------
    def _send(self, code, body, content_type="application/json", headers=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        """Request body bytes, or None for a malformed/oversized
        Content-Length (callers answer 400, never guess)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length < 0 or length > 64 * 1024:
            return None
        return self.rfile.read(length) if length else b""

    # -- routes --------------------------------------------------------
    def do_GET(self):
        self.path = urlparse(self.path).path
        if self.path == "/health":
            self._send(200, json.dumps(
                {"status": "ok", "build": "pass15-multi-intent",
                 "verdict_mode": configured_data_mode(),
                 "browser_call": all(os.environ.get(n)
                                     for n in TOKEN_ENV_VARS),
                 "verdict_cache": cache_stats(),
                 "llm_providers": [p["name"] for p in self.server.llm.providers]}))
        elif self.path in ("/", "/browser_call.html"):
            page = Path(__file__).with_name("browser_call.html")
            if page.exists():
                self._send(200, page.read_text(), "text/html; charset=utf-8",
                           headers={"Cache-Control": "no-cache",
                                    "X-Content-Type-Options": "nosniff",
                                    "Referrer-Policy": "no-referrer"})
            else:
                self._send(404, json.dumps({"error": "page not found"}))
        elif self.path == "/favicon.ico":
            self._send(204, b"")
        elif self.path == "/token":
            self._handle_token()
        else:
            self._send(404, json.dumps({"error": "not found"}))


    def do_HEAD(self):
        # Link previews and uptime checks probe with HEAD; answer like
        # GET on the public paths instead of BaseHTTPRequestHandler 501.
        self.path = urlparse(self.path).path
        if self.path in ("/", "/browser_call.html", "/health",
                         "/favicon.ico"):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def _client_ip(self):
        # Behind Railway's proxy the real client is the first
        # X-Forwarded-For hop; direct/local runs fall back to socket.
        forwarded = self.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0]

    def _handle_token(self):
        ip = self._client_ip()
        if not self.server.token_limiter.allow("token:" + ip):
            log_event("token_rate_limited", ip,
                      self.server.guard.config.hash_salt)
            self._send(429, json.dumps(
                {"error": "rate_limited",
                 "detail": "Too many token requests. Try again later."}),
                headers={"Cache-Control": "no-store"})
            return
        try:
            token, identity, ttl = mint_voice_token()
        except KeyError as exc:
            self._send(501, json.dumps({
                "error": "not_configured",
                "missing_env": str(exc).strip("'").split(","),
                "detail": "Browser calling needs a Twilio API key + "
                          "TwiML App; see README. Use /chat meanwhile."}),
                headers={"Cache-Control": "no-store"})
            return
        log_event("token_minted", identity,
                  self.server.guard.config.hash_salt)
        self._send(200, json.dumps({"token": token, "identity": identity,
                                    "expires_in": ttl}),
                   headers={"Cache-Control": "no-store"})

    def do_POST(self):
        self.path = urlparse(self.path).path
        if self.path == "/twiml":
            self._handle_twiml()
        elif self.path == "/chat":
            self._handle_chat()
        else:
            self._send(404, json.dumps({"error": "not found"}))

    def _handle_twiml(self):
        body = self._read_body()
        if body is None:
            self._send(400, json.dumps({"error": "bad request body"}))
            return
        raw = body.decode("utf-8", "replace")
        # keep_blank_values: Twilio signs empty params too (Called=&To=
        # on browser calls); dropping them breaks signature validation.
        params = {k: v[0] for k, v in
                  parse_qs(raw, keep_blank_values=True).items()}
        auth_token = os.environ.get("TWILIO_AUTH_TOKEN", "")
        if auth_token:
            # Twilio signs the exact URL it POSTed to. Try the
            # configured public URL and the Host-derived URL so a
            # stale/mistyped HOTLINE_PUBLIC_URL can't lock calls out.
            candidates = []
            public = os.environ.get("HOTLINE_PUBLIC_URL", "").rstrip("/")
            if public:
                candidates.append(public + "/twiml")
                candidates.append(public)
            host = self.headers.get("Host", "")
            if host:
                candidates.append(f"https://{host}/twiml")
            signature = self.headers.get("X-Twilio-Signature", "")
            if not any(validate_twilio_signature(
                    url, params, signature, auth_token)
                    for url in candidates):
                self._send(403, json.dumps({"error": "bad signature"}))
                return
        wss_url = os.environ.get("HOTLINE_WSS_URL", "")
        if not wss_url:
            host = self.headers.get("Host", "localhost")
            wss_url = f"wss://{host}/relay"
        self._send(200, build_twiml(wss_url), "text/xml; charset=utf-8")

    def _handle_chat(self):
        body = self._read_body()
        if body is None:
            self._send(400, json.dumps({"error": "bad request body"}))
            return
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            self._send(400, json.dumps({"error": "invalid json"}))
            return
        if not isinstance(payload, dict):
            self._send(400, json.dumps({"error": "invalid json"}))
            return
        message = payload.get("message") or ""
        if not isinstance(message, str):
            self._send(400, json.dumps({"error": "invalid message"}))
            return
        session_id = payload.get("session_id")
        if not isinstance(session_id, str) or not session_id \
                or len(session_id) > 128:
            session_id = uuid.uuid4().hex
        guard = self.server.guard
        with self.server.chat_lock:
            # Prune dead sessions so the dict cannot grow forever.
            dead = [sid for sid, s in self.server.chat_sessions.items()
                    if s.ended or s.idle_expired()]
            for sid in dead:
                del self.server.chat_sessions[sid]
            session = self.server.chat_sessions.get(session_id)
            if session is None:
                # _client_ip reads X-Forwarded-For behind Railway;
                # client_address is the proxy, which made the per-IP
                # limit one global bucket for every judge. Chat also
                # counts against its own daily cap, not the call cap.
                ok, reason = guard.check_call(
                    caller_id="chat:" + session_id,
                    ip=self._client_ip(), channel="chat")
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
        started = time.monotonic()
        with session._answer_lock:
            session.turns += 1
            session.last_activity = session.clock()
            if session._check_limits():
                reply = LIMIT
            else:
                outgoing = session._answer(message)
                reply = "".join(m.get("token", "") for m in outgoing
                                if m.get("type") == "text").strip()
        self._send(200, json.dumps({
            "session_id": session_id, "reply": reply,
            "latency_ms": round((time.monotonic() - started) * 1000),
            "cached": session.last_meta.get("cached")}))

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
        send_lock = threading.Lock()

        def emit(messages):
            # Filler/progress speech from the verdict path (and its
            # progress timer thread) sends immediately, not after
            # the fetch completes.
            with send_lock:
                for out in messages:
                    try:
                        self.connection.sendall(
                            ws_encode_frame(json.dumps(out)))
                    except (BrokenPipeError, ConnectionError, OSError):
                        return  # caller hung up mid-speech

        session = RelaySession(guard=self.server.guard, llm=self.server.llm,
                               emit=emit)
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
                    frame = ws_decode_frame_full(buffer)
                    if frame is None:
                        break
                    fin, opcode, payload, consumed = frame
                    buffer = buffer[consumed:]
                    if opcode == 0x8:  # close
                        self.connection.sendall(ws_encode_frame(b"", 0x8))
                        return
                    if opcode == 0x9:  # ping -> pong
                        self.connection.sendall(ws_encode_frame(payload, 0xA))
                        continue
                    if opcode in (0x1, 0x0):
                        fragments += payload
                        if not fin:
                            continue  # wait for continuation frames
                        if len(fragments) > MAX_FRAME_BYTES:
                            fragments = b""
                            continue
                        try:
                            msg = json.loads(fragments.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError):
                            fragments = b""
                            continue
                        fragments = b""
                        if msg.get("type") in ("prompt", "dtmf") and msg.get("last", True):
                            # Worker thread: recv loop stays free to
                            # read interrupt/partial messages during a
                            # slow verdict fetch (barge-in root cause
                            # was this loop blocking synchronously).
                            def _work(m=msg):
                                gen_before = session.speech_generation
                                out = session.handle_message(m)
                                # Drop stale reply if caller barged in
                                # or a newer prompt superseded this one
                                # (generation bumped beyond our turn).
                                if session.speech_generation > gen_before + 1:
                                    return
                                emit(out)
                            threading.Thread(target=_work, daemon=True).start()
                        else:
                            emit(session.handle_message(msg))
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
    if os.environ.get("HOTLINE_WARM_CACHE", "1") != "0":
        # First judge call should hit a warm verdict cache, not a
        # cold multi-second live fetch. Background, best-effort.
        threading.Thread(target=warm_cache, daemon=True,
                         name="warm-verdict-cache").start()
    print(f"token hotline on http://{host}:{port} "
          f"(chat at /, health at /health, relay ws at /relay)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
