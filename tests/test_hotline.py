"""Stdlib unittest suite. Fixture mode only: no network, no live
CoinGecko, no Twilio, no LLM keys (env scrubbed in setUpModule)."""
import base64
import hashlib
import hmac
import json
import os
import re
import sys
import unittest
from pathlib import Path

for _key in ("COINGECKO_API_KEY", "COINGECKO_DEMO_API_KEY",
             "NVIDIA_API_KEY", "GROQ_API_KEY",
             "GEMINI_API_KEY", "TWILIO_AUTH_TOKEN"):
    os.environ.pop(_key, None)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fraud
import llm_chain
import relay_server
import verdict


class VerdictFixtureTests(unittest.TestCase):
    def test_sol_pass_92(self):
        r = verdict.get_verdict("Solana", mode="fixture")
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["score"], 92)
        self.assertGreater(r["numbers"]["liquidity_usd"], 1_000_000)
        self.assertIsNotNone(r["numbers"]["gt_score"])

    def test_weirdcat_fail_21(self):
        r = verdict.get_verdict("check Weird Cat please", mode="fixture")
        self.assertEqual(r["verdict"], "FAIL")
        self.assertEqual(r["score"], 21)
        self.assertTrue(r["top_reasons"])

    def test_funny_caution_and_ant_fail(self):
        self.assertEqual(verdict.get_verdict("FUNNY", mode="fixture")["verdict"],
                         "CAUTION")
        ant = verdict.get_verdict("ant", mode="fixture")
        self.assertEqual((ant["verdict"], ant["score"]), ("FAIL", 58))

    def test_address_input(self):
        r = verdict.get_verdict(
            "So11111111111111111111111111111111111111112", mode="fixture")
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["matched_by"], "address")

    def test_unknown_never_guesses(self):
        r = verdict.get_verdict("some random coin xyz", mode="fixture")
        self.assertEqual(r["verdict"], "UNKNOWN")
        self.assertTrue(r["needs_clarification"])
        self.assertIn("will not guess", r["spoken_script"])

    def test_ambiguous_never_guesses(self):
        r = verdict.get_verdict("solana or weird cat?", mode="fixture")
        self.assertEqual(r["verdict"], "UNKNOWN")
        self.assertEqual(r["reason"], "ambiguous")


class SpokenScriptTests(unittest.TestCase):
    def test_script_sanity_all_demo_tokens(self):
        for name in ("Solana", "Funny Money", "Weird Cat", "Ant"):
            r = verdict.get_verdict(name, mode="fixture")
            script = r["spoken_script"]
            self.assertTrue(script.startswith(
                "Using captured demo data, not live numbers. "
                + r["verdict"].title() + "."), script)
            self.assertIn("not financial advice", script)
            self.assertLessEqual(len(script), 421)
            self.assertNotRegex(script, r"[#*_`>\[\]$%/]")
            numbers = re.findall(r"\d+(?:\.\d+)?", script)
            self.assertLessEqual(len(numbers), 3, script)


class HolderRiskPhrasingTests(unittest.TestCase):
    """Dec 26: holder-risk lines were garbled by digit-stripping,
    e.g. live "Largest on-chain account holds and no labeled holder
    data clears it single-wallet dump risk." Lock clean phrasing
    for every holder shape the rubric emits."""

    CASES = {
        "Largest on-chain account holds 62.4% and no labeled holder "
        "data clears it — single-wallet dump risk (chain-verified).":
            "A single on-chain account holds more than half the "
            "supply, and no labeled holder data clears it, so one "
            "wallet could dump the price",
        "Largest non-LP holder controls 71.2% — single-wallet dump risk.":
            "The largest holder controls more than half the supply, "
            "so one wallet could dump the price",
        "Top-10 holders control 68.3% of supply (on-chain).":
            "The top ten holders control more than half the supply",
        "Top-10 holders control 41.0% of supply (per CoinGecko).":
            "The top ten holders control a large share of the supply",
        "Holder concentration unknown — top-holder data missing, scored 0.":
            "Holder concentration is unknown because top-holder "
            "data is missing",
        "Holder cross-check disagrees: CoinGecko top-10 40.0% vs "
        "chain 65.0% — chain wins.":
            "Holder data sources disagree, so the on-chain figures "
            "were used",
        "Holder count not reported by the API for this token.":
            "The holder count was not reported for this token",
    }

    def test_holder_shapes_speak_cleanly(self):
        for raw, expected in self.CASES.items():
            clean = verdict._sanitise_reason(raw)
            self.assertEqual(clean, expected, raw)
            self.assertNotRegex(clean, r"[\d$%#*_`>\[\]/]")
            for garble in ("holds and", "controls single",
                           "missing scored", "vs chain chain"):
                self.assertNotIn(garble, clean)

    def test_holder_reason_in_all_verdict_classes(self):
        holder_fail = ("Largest on-chain account holds 62.4% and no "
                       "labeled holder data clears it — single-wallet "
                       "dump risk (chain-verified).")
        top10_risk = "Top-10 holders control 68.3% of supply (on-chain)."
        shapes = {
            "PASS": {"risks": [top10_risk]},
            "CAUTION": {"risks": [top10_risk]},
            "FAIL": {"hard_fails": [holder_fail]},
        }
        for label, sidecar in shapes.items():
            sidecar.setdefault("components", [])
            script = verdict.build_spoken_script(
                "Weird Cat", label, 34, 3_000, sidecar)
            self.assertTrue(script.startswith(label.title() + "."),
                            script)
            self.assertNotIn("holds and", script)
            self.assertNotIn("controls single", script)
            self.assertIn("more than half the supply", script)
            numbers = re.findall(r"\d+(?:\.\d+)?", script)
            self.assertLessEqual(len(numbers), 3, script)


class IntentParserTests(unittest.TestCase):
    def test_rule_intents(self):
        cases = {
            "check Solana": "check_token",
            "what about weird cat": "check_token",
            "yes": "yes", "no": "no",
            "repeat that": "repeat",
            "help": "help",
            "goodbye": "goodbye",
            "hmm banana": "unknown",
        }
        for text, expected in cases.items():
            self.assertEqual(llm_chain.parse_intent_rule(text)["intent"],
                             expected, text)

    def test_zero_key_chain_falls_back_to_rules(self):
        chain = llm_chain.LLMChain(environ={})
        self.assertFalse(chain.available)
        self.assertEqual(chain.extract_intent("check Ant")["intent"],
                         "check_token")
        script = "Fail. Ant scores 58 out of 100. Not financial advice."
        self.assertEqual(chain.rephrase_verdict(script, "Fail"), script)

    def test_rephrase_validation(self):
        original = "Pass. Solana scores 92 out of 100. Not financial advice."
        self.assertTrue(llm_chain.validate_rephrase(
            original,
            "Pass. Solana scores 92 out of 100. This is not financial advice.",
            "Pass"))
        # Changed number -> discard.
        self.assertFalse(llm_chain.validate_rephrase(
            original, "Pass. Solana scores 99 out of 100.", "Pass"))
        # Changed verdict -> discard.
        self.assertFalse(llm_chain.validate_rephrase(
            original, "Fail. Solana scores 92 out of 100.", "Pass"))


class FraudTests(unittest.TestCase):
    def test_rate_limiter_window(self):
        now = [1000.0]
        limiter = fraud.RateLimiter(2, window_seconds=60,
                                    clock=lambda: now[0])
        self.assertTrue(limiter.allow("k"))
        self.assertTrue(limiter.allow("k"))
        self.assertFalse(limiter.allow("k"))
        now[0] += 61
        self.assertTrue(limiter.allow("k"))

    def test_blocked_prefix_and_daily_cap(self):
        cfg = fraud.FraudConfig(environ={
            "HOTLINE_BLOCKED_PREFIXES": "+1900",
            "HOTLINE_DAILY_CALL_CAP": "1",
            "HOTLINE_CALLS_PER_NUMBER_PER_HOUR": "100",
            "HOTLINE_CALLS_PER_IP_PER_HOUR": "100",
        })
        guard = fraud.FraudGuard(config=cfg)
        ok, reason = guard.check_call(caller_id="+19005551234")
        self.assertEqual((ok, reason), (False, "blocked_prefix"))
        self.assertTrue(guard.check_call(caller_id="+919999999999")[0])
        ok, reason = guard.check_call(caller_id="+918888888888")
        self.assertEqual((ok, reason), (False, "daily_cap"))

    def test_input_cap_and_hashed_logging(self):
        guard = fraud.FraudGuard(config=fraud.FraudConfig(environ={}))
        self.assertFalse(guard.validate_input("x" * 501)[0])
        record = fraud.log_event("test", caller_id="+919999999999",
                                 api_key="should-not-appear")
        dumped = json.dumps(record)
        self.assertNotIn("919999999999", dumped)
        self.assertNotIn("should-not-appear", dumped)


def make_session():
    cfg = fraud.FraudConfig(environ={
        "HOTLINE_DAILY_CALL_CAP": "1000",
        "HOTLINE_CALLS_PER_NUMBER_PER_HOUR": "1000",
    })
    return relay_server.RelaySession(
        guard=fraud.FraudGuard(config=cfg),
        llm=llm_chain.LLMChain(environ={}),
        verdict_fn=lambda q: verdict.get_verdict(q, mode="fixture"))


def spoken(outgoing):
    return "".join(m.get("token", "") for m in outgoing
                   if m.get("type") == "text")


class RelaySessionTests(unittest.TestCase):
    """Fake transport: drive RelaySession with protocol dicts."""

    def test_setup_greeting_and_language(self):
        s = make_session()
        out = s.handle_message({"type": "setup", "callSid": "CA1",
                                "from": "+919999999999",
                                "customParameters": {}})
        self.assertEqual(out[0]["type"], "language")
        # Greeting is the TwiML welcomeGreeting; setup must not repeat it.
        self.assertNotIn("Welcome", spoken(out))
        self.assertIn("Welcome", relay_server.GREETING)
        self.assertIn("check Weird Cat", relay_server.GREETING)

    def test_prompt_verdict_repeat_dtmf_goodbye(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        # Partial prompt is ignored until last=True.
        self.assertEqual(s.handle_message(
            {"type": "prompt", "voicePrompt": "check sol", "last": False}), [])
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "check Solana", "last": True})
        self.assertIn("Pass.", spoken(out))
        out = s.handle_message({"type": "dtmf", "digit": "1"})
        self.assertIn("Pass.", spoken(out))
        out = s.handle_message({"type": "interrupt",
                                "utteranceUntilInterrupt": "Pass"})
        self.assertEqual(out, [])
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "goodbye", "last": True})
        self.assertEqual(out[-1]["type"], "end")
        self.assertTrue(s.ended)

    def test_unknown_token_clarifies(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "check banana coin",
                                "last": True})
        self.assertIn("will not guess", spoken(out))

    def test_turn_cap_ends_call(self):
        s = make_session()
        s.guard.config.max_turns = 1
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        s.handle_message({"type": "prompt", "voicePrompt": "help",
                          "last": True})
        out = s.handle_message({"type": "prompt", "voicePrompt": "help",
                                "last": True})
        self.assertEqual(out[-1]["type"], "end")


class FillerFuzzyCacheTests(unittest.TestCase):
    def test_mishearings_resolve(self):
        for heard, verdict_word in (("check wired cat", "FAIL"),
                                    ("check salana", "PASS"),
                                    ("check and", "FAIL")):
            r = verdict.get_verdict(heard, mode="fixture")
            self.assertEqual(r["verdict"], verdict_word, heard)
            self.assertFalse(r["needs_clarification"], heard)

    def test_high_confidence_fuzzy_resolves(self):
        r = verdict.get_verdict("check solanna", mode="fixture")
        self.assertEqual((r["verdict"], r["matched_by"]), ("PASS", "fuzzy"))

    def test_medium_confidence_asks_confirmation(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "check weird dog",
                                "last": True})
        self.assertIn("Did you mean Weird Cat?", spoken(out))
        out = s.handle_message({"type": "prompt", "voicePrompt": "yes",
                                "last": True})
        self.assertIn("Fail.", spoken(out))

    def test_confirmation_no_recovers(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        s.handle_message({"type": "prompt",
                          "voicePrompt": "check weird dog", "last": True})
        out = s.handle_message({"type": "prompt", "voicePrompt": "no",
                                "last": True})
        self.assertIn("No problem", spoken(out))
        self.assertFalse(s.ended)

    def test_filler_precedes_verdict_and_repeat_excludes_it(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "check Weird Cat",
                                "last": True})
        self.assertTrue(spoken(out).startswith("Checking Weird Cat now."))
        self.assertFalse(out[0]["last"])
        out = s.handle_message({"type": "dtmf", "digit": "1"})
        self.assertNotIn("Checking", spoken(out))
        self.assertIn("Fail.", spoken(out))

    def test_emit_filler_sent_before_verdict(self):
        emitted = []
        cfg = fraud.FraudConfig(environ={"HOTLINE_DAILY_CALL_CAP": "1000"})
        s = relay_server.RelaySession(
            guard=fraud.FraudGuard(config=cfg),
            llm=llm_chain.LLMChain(environ={}),
            verdict_fn=lambda q: verdict.get_verdict(q, mode="fixture"),
            emit=emitted.extend)
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "check Solana", "last": True})
        self.assertEqual(len(emitted), 1)
        self.assertIn("Checking Solana now.", emitted[0]["token"])
        self.assertFalse(emitted[0]["last"])
        self.assertIn("Pass.", spoken(out))
        self.assertNotIn("Checking", spoken(out))

    def test_verdict_cache_hit(self):
        verdict._cache.clear()
        first = verdict.get_verdict("Ant", mode="fixture")
        second = verdict.get_verdict("ant", mode="fixture")
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(second["latency_ms"], 0)
        self.assertEqual(first["score"], second["score"])

    def test_hints_cover_demo_names(self):
        xml = relay_server.build_twiml("wss://example.test/relay")
        for hint in ("Solana", "Funny Money", "Weird Cat", "Ant",
                     "goodbye"):
            self.assertIn(hint, xml)
        self.assertIn('language="en-US"', xml)


class TwimlAndSignatureTests(unittest.TestCase):
    def test_twiml_generation_and_escaping(self):
        xml = relay_server.build_twiml("wss://example.test/relay?a=1&b=2")
        self.assertIn("<ConversationRelay", xml)
        self.assertIn("wss://example.test/relay?a=1&amp;b=2", xml)
        self.assertIn("welcomeGreeting=", xml)

    def test_signature_validation(self):
        url = "https://example.test/twiml"
        params = {"From": "+919999999999", "CallSid": "CA1"}
        payload = url + "".join(k + params[k] for k in sorted(params))
        sig = base64.b64encode(hmac.new(
            b"test-token", payload.encode(), hashlib.sha1).digest()).decode()
        self.assertTrue(relay_server.validate_twilio_signature(
            url, params, sig, "test-token"))
        self.assertFalse(relay_server.validate_twilio_signature(
            url, params, sig, "wrong-token"))
        self.assertFalse(relay_server.validate_twilio_signature(
            url, params, "", "test-token"))


class WebSocketFramingTests(unittest.TestCase):
    def test_masked_client_frame_roundtrip(self):
        payload = json.dumps({"type": "prompt", "voicePrompt": "help",
                              "last": True}).encode()
        mask = b"\x01\x02\x03\x04"
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        frame = bytes([0x81, 0x80 | len(payload)]) + mask + masked
        opcode, decoded, consumed = relay_server.ws_decode_frame(frame)
        self.assertEqual(opcode, 0x1)
        self.assertEqual(decoded, payload)
        self.assertEqual(consumed, len(frame))
        # Incomplete buffer waits for more bytes.
        self.assertIsNone(relay_server.ws_decode_frame(frame[:3]))

    def test_server_frame_and_accept_key(self):
        frame = relay_server.ws_encode_frame("hello")
        self.assertEqual(frame[0], 0x81)
        self.assertEqual(frame[2:], b"hello")
        # RFC 6455 example vector.
        self.assertEqual(
            relay_server.ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")


if __name__ == "__main__":
    unittest.main()


MOCK_TOKEN_ENV = {
    "TWILIO_ACCOUNT_SID": "AC" + "0" * 32,
    "TWILIO_API_KEY_SID": "SK" + "1" * 32,
    "TWILIO_API_KEY_SECRET": "mock-secret-for-tests-only",
    "TWILIO_TWIML_APP_SID": "AP" + "2" * 32,
}


def _b64url_decode(segment):
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


class VoiceTokenTests(unittest.TestCase):
    def test_jwt_structure_grants_and_signature(self):
        token, identity, ttl = relay_server.mint_voice_token(
            environ=dict(MOCK_TOKEN_ENV), now=1_700_000_000)
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        payload = json.loads(_b64url_decode(payload_b64))
        self.assertEqual(header, {"typ": "JWT", "alg": "HS256",
                                  "cty": "twilio-fpa;v=1"})
        self.assertEqual(payload["iss"], MOCK_TOKEN_ENV["TWILIO_API_KEY_SID"])
        self.assertEqual(payload["sub"], MOCK_TOKEN_ENV["TWILIO_ACCOUNT_SID"])
        self.assertEqual(payload["jti"],
                         MOCK_TOKEN_ENV["TWILIO_API_KEY_SID"] + "-1700000000")
        self.assertEqual(ttl, 3600)
        self.assertEqual(payload["exp"] - payload["iat"], 3600)
        self.assertRegex(identity, r"^[A-Za-z0-9_]+$")
        self.assertEqual(payload["grants"]["identity"], identity)
        voice = payload["grants"]["voice"]
        self.assertEqual(voice["incoming"], {"allow": True})
        self.assertEqual(voice["outgoing"]["application_sid"],
                         MOCK_TOKEN_ENV["TWILIO_TWIML_APP_SID"])
        expected = hmac.new(
            MOCK_TOKEN_ENV["TWILIO_API_KEY_SECRET"].encode(),
            (header_b64 + "." + payload_b64).encode(),
            hashlib.sha256).digest()
        self.assertTrue(hmac.compare_digest(
            _b64url_decode(signature_b64), expected))
        # Secret never appears in the token itself.
        self.assertNotIn(MOCK_TOKEN_ENV["TWILIO_API_KEY_SECRET"], token)

    def test_identity_random_per_session(self):
        _, first, _ = relay_server.mint_voice_token(environ=dict(MOCK_TOKEN_ENV))
        _, second, _ = relay_server.mint_voice_token(environ=dict(MOCK_TOKEN_ENV))
        self.assertNotEqual(first, second)

    def test_missing_env_raises_with_names(self):
        with self.assertRaises(KeyError) as ctx:
            relay_server.mint_voice_token(environ={})
        for name in relay_server.TOKEN_ENV_VARS:
            self.assertIn(name, str(ctx.exception))


class TokenEndpointTests(unittest.TestCase):
    """Real HTTP round-trip on an ephemeral port, mock env only."""

    def _serve(self, env):
        import threading
        import urllib.request
        from unittest import mock
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in relay_server.TOKEN_ENV_VARS:
            if name not in env:
                os.environ.pop(name, None)
        if True:
            server = relay_server.HotlineServer(
                ("127.0.0.1", 0), relay_server.Handler,
                guard=fraud.FraudGuard(config=fraud.FraudConfig(environ={})),
                llm=llm_chain.LLMChain(environ={}))
            thread = threading.Thread(target=server.serve_forever,
                                      daemon=True)
            thread.start()
            return server, urllib.request

    def _get_token(self, server, urllib_request):
        url = f"http://127.0.0.1:{server.server_address[1]}/token"
        try:
            with urllib_request.urlopen(url, timeout=5) as res:
                return res.status, json.loads(res.read()), res.headers
        except urllib_request.HTTPError as err:
            return err.code, json.loads(err.read()), err.headers

    def test_token_endpoint_mints_and_rate_limits(self):
        env = dict(MOCK_TOKEN_ENV)
        env["HOTLINE_TOKEN_PER_IP_PER_HOUR"] = "1"
        server, urllib_request = self._serve(env)
        try:
            status, body, headers = self._get_token(server, urllib_request)
            self.assertEqual(status, 200)
            self.assertEqual(body["expires_in"], 3600)
            self.assertEqual(len(body["token"].split(".")), 3)
            self.assertEqual(headers.get("Cache-Control"), "no-store")
            status, body, _ = self._get_token(server, urllib_request)
            self.assertEqual(status, 429)
            self.assertEqual(body["error"], "rate_limited")
        finally:
            server.shutdown()
            server.server_close()

    def test_token_endpoint_501_when_unconfigured(self):
        server, urllib_request = self._serve({})
        try:
            status, body, _ = self._get_token(server, urllib_request)
            self.assertEqual(status, 501)
            self.assertEqual(body["error"], "not_configured")
            self.assertEqual(sorted(body["missing_env"]),
                             sorted(relay_server.TOKEN_ENV_VARS))
        finally:
            server.shutdown()
            server.server_close()


class BargeInTests(unittest.TestCase):
    """Dec 23 user bug: agent kept speaking/repeating over caller."""

    def test_twiml_interruptible_any_not_true(self):
        xml = relay_server.build_twiml("wss://example.test/relay")
        self.assertIn('interruptible="any"', xml)
        self.assertIn('welcomeGreetingInterruptible="any"', xml)
        self.assertIn('dtmfDetection="true"', xml)
        self.assertNotIn('interruptible="true"', xml)

    def test_text_tokens_interruptible(self):
        toks = relay_server.text_tokens("One. Two.")
        self.assertTrue(all(t["interruptible"] and t["preemptible"]
                            for t in toks))

    def test_interrupt_during_fetch_suppresses_verdict(self):
        import threading, time
        emitted = []
        def slow_verdict(q):
            time.sleep(0.3)
            return {"verdict": "FAIL", "score": 21, "mode": "fixture",
                    "spoken_script": "Fail. Weird Cat scores 21.",
                    "cached": False, "latency_ms": 300}
        s = relay_server.RelaySession(verdict_fn=slow_verdict,
                                      emit=emitted.extend)
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+10000000000"})
        result = {}
        t = threading.Thread(target=lambda: result.setdefault(
            "out", s.handle_message(
                {"type": "prompt", "voicePrompt": "check Weird Cat",
                 "last": True})))
        t.start()
        time.sleep(0.05)
        s.handle_message({"type": "interrupt",
                          "utteranceUntilInterrupt": "Checking"})
        t.join()
        self.assertEqual(result["out"], [])  # stale verdict dropped
        spoken = "".join(m.get("token", "") for m in emitted)
        self.assertNotIn("scores 21", spoken)

    def test_partial_prompt_bumps_generation(self):
        s = relay_server.RelaySession()
        gen = s.speech_generation
        s.handle_message({"type": "prompt", "voicePrompt": "check Sol",
                          "last": False})
        self.assertGreater(s.speech_generation, gen)

    def test_new_prompt_after_interrupt_answers(self):
        s = relay_server.RelaySession()
        s.handle_message({"type": "setup", "callSid": "CA2",
                          "from": "+10000000000"})
        s.handle_message({"type": "interrupt",
                          "utteranceUntilInterrupt": "Welcome"})
        out = s.handle_message({"type": "prompt",
                                "voicePrompt": "check Weird Cat",
                                "last": True})
        self.assertIn("21", "".join(m.get("token", "") for m in out))


class ActLayerTests(unittest.TestCase):
    """Exit quote + watchlist: act beyond answering (Dec 23 pass 3)."""

    def _say(self, s, text):
        return spoken(s.handle_message(
            {"type": "prompt", "voicePrompt": text, "last": True}))

    def test_act_intents(self):
        cases = {"exit quote for Weird Cat": "exit_quote",
                 "what if I sell Solana": "exit_quote",
                 "watch Weird Cat": "watch_token",
                 "watch it": "watch_token",
                 "what am I watching": "watchlist",
                 "stop watching Weird Cat": "unwatch",
                 "check Solana": "check_token",
                 # Dec 24 voice-variant pass: watchlist noun must not
                 # hijack add/remove; wider exit/watch phrasings.
                 "add it to my watchlist": "watch_token",
                 "put Weird Cat on my watch list": "watch_token",
                 "keep an eye on it": "watch_token",
                 "remove Weird Cat from my watchlist": "unwatch",
                 "take Weird Cat off my watchlist": "unwatch",
                 "stop tracking it": "unwatch",
                 "list my watched tokens": "watchlist",
                 "how much would I lose if I sold": "exit_quote",
                 "what's the exit cost": "exit_quote",
                 "quote me an exit": "exit_quote",
                 "what's my exit": "exit_quote",
                 "how hard is it to exit Weird Cat": "exit_quote",
                 "watch out, is Weird Cat a scam": "check_token"}
        for text, expected in cases.items():
            self.assertEqual(llm_chain.parse_intent_rule(text)["intent"],
                             expected, text)

    def test_exit_quote_uses_measured_impact(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        out = self._say(s, "exit quote for Weird Cat")
        self.assertIn("Exit quote for Weird Cat", out)
        self.assertIn("30.5 percent", out)  # fixture impact, not invented
        self.assertIn("not a trade", out)
        self.assertIn("not financial advice", out)
        out = self._say(s, "exit quote for Solana")
        self.assertIn("less than a tenth of one percent", out)

    def test_watch_list_unwatch_and_last_token(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self._say(s, "check Weird Cat")
        out = self._say(s, "watch it")  # no name: last checked token
        self.assertIn("Watching Weird Cat", out)
        out = self._say(s, "what am I watching")
        self.assertIn("Weird Cat, Fail at 21", out)
        out = self._say(s, "stop watching Weird Cat")
        self.assertIn("Stopped watching Weird Cat", out)
        out = self._say(s, "what am I watching")
        self.assertIn("not watching anything", out)

    def test_watch_alert_on_verdict_flip(self):
        results = [
            {"verdict": "CAUTION", "score": 60, "name": "Funny Money",
             "needs_clarification": False, "numbers": {},
             "spoken_script": "Caution. Funny Money scores 60 out of 100. "
                              "This is a risk screen, not financial advice."},
            {"verdict": "FAIL", "score": 30, "name": "Funny Money",
             "needs_clarification": False, "numbers": {},
             "spoken_script": "Fail. Funny Money scores 30 out of 100. "
                              "This is a risk screen, not financial advice."},
        ]
        cfg = fraud.FraudConfig(environ={
            "HOTLINE_DAILY_CALL_CAP": "1000",
            "HOTLINE_CALLS_PER_NUMBER_PER_HOUR": "1000"})
        s = relay_server.RelaySession(
            guard=fraud.FraudGuard(config=cfg),
            llm=llm_chain.LLMChain(environ={}),
            verdict_fn=lambda q: results.pop(0))
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self.assertIn("Watching Funny Money",
                      self._say(s, "watch Funny Money"))
        out = self._say(s, "check Funny Money")
        self.assertIn("Alert. Funny Money changed from Caution to Fail",
                      out)


class ActGuardTests(unittest.TestCase):
    """Dec 27 judge-phrasing audit (49 phrasings, 24/9/16 pass/
    clarify/wrong -> 35/9/5): the act layer must never act on a
    token the caller did not name. Live before-fix, after checking
    Weird Cat, "exit quote for BananaCoin" quoted Weird Cat and
    "watch BananaCoin" watched it."""

    def _say(self, s, text):
        return spoken(s.handle_message(
            {"type": "prompt", "voicePrompt": text, "last": True}))

    def _primed(self, watch=False):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self._say(s, "check Weird Cat")
        if watch:
            self._say(s, "watch it")
        return s

    def test_named_unknown_act_clarifies_never_guesses_last(self):
        # "watch Solana and Weird Cat" used to clarify here; pass 15
        # multi-intent now watches both named tokens (see
        # MultiIntentTests) — still never an unnamed/last token.
        for phrase in ("exit quote for BananaCoin", "watch BananaCoin",
                       "keep an eye on BananaCoin"):
            s = self._primed()
            out = self._say(s, phrase)
            self.assertIn("will not guess", out, phrase)
            self.assertNotIn("Exit quote for Weird Cat", out, phrase)
            self.assertNotIn("Watching Weird Cat", out, phrase)
            self.assertEqual(s.watchlist, [], phrase)

    def test_named_unknown_unwatch_removes_nothing(self):
        s = self._primed(watch=True)
        out = self._say(s, "stop watching BananaCoin")
        self.assertIn("will not guess", out)
        self.assertEqual([e["name"] for e in s.watchlist], ["Weird Cat"])

    def test_bare_act_reference_still_uses_last_token(self):
        s = self._primed()
        self.assertIn("Exit quote for Weird Cat",
                      self._say(s, "exit quote please"))
        self.assertIn("Exit quote for Weird Cat",
                      self._say(s, "how much would I lose if I sold"))
        self.assertIn("Watching Weird Cat", self._say(s, "watch it"))
        self.assertIn("Stopped watching Weird Cat",
                      self._say(s, "stop watching"))

    def test_negated_act_and_exit_call_guards(self):
        cases = {"don't watch Weird Cat": "unknown",
                 "don't check Solana": "unknown",
                 "don't sell me anything, check Weird Cat": "check_token",
                 "don't exit yet, watch Weird Cat": "watch_token",
                 "don't stop watching Weird Cat": "watchlist",
                 "how do I exit this call": "goodbye",
                 "watch out, is Weird Cat a scam": "check_token",
                 "check Solana": "check_token"}
        for text, expected in cases.items():
            self.assertEqual(llm_chain.parse_intent_rule(text)["intent"],
                             expected, text)
        s = self._primed(watch=True)
        out = self._say(s, "don't stop watching Weird Cat")
        self.assertIn("you are watching: Weird Cat", out)
        self.assertEqual([e["name"] for e in s.watchlist], ["Weird Cat"])


class SynonymTests(unittest.TestCase):
    """Dec 28 synonym pass: the 5 coverage families left from the
    Dec 27 audit (dump / keep tabs / follow / clear / delete) went
    8/25 -> 25/25 on a synonym+guard intent set, with the Dec 27
    never-guess guard intact for named-unknown synonyms."""

    def _say(self, s, text):
        return spoken(s.handle_message(
            {"type": "prompt", "voicePrompt": text, "last": True}))

    def _primed(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self._say(s, "check Weird Cat")
        return s

    def test_synonym_intents_and_guards(self):
        cases = {"dump it": "exit_quote",
                 "dump Weird Cat": "exit_quote",
                 "keep tabs on it": "watch_token",
                 "follow Weird Cat": "watch_token",
                 "clear my watchlist": "clear_watchlist",
                 "delete Weird Cat from my watchlist": "unwatch",
                 "unfollow Weird Cat": "unwatch",
                 "is Weird Cat a dump risk": "check_token",
                 "who can dump Weird Cat": "check_token",
                 "don't dump Weird Cat": "unknown",
                 "don't stop following Weird Cat": "watchlist",
                 "follow up on Weird Cat": "check_token"}
        for text, expected in cases.items():
            self.assertEqual(llm_chain.parse_intent_rule(text)["intent"],
                             expected, text)

    def test_bare_synonyms_act_on_last_token(self):
        s = self._primed()
        self.assertIn("Exit quote for Weird Cat", self._say(s, "dump it"))
        self.assertIn("Watching Weird Cat",
                      self._say(s, "keep tabs on it"))
        self.assertIn("Stopped watching Weird Cat",
                      self._say(s, "delete it"))
        self.assertIn("Watching Weird Cat", self._say(s, "follow it"))
        out = self._say(s, "clear my watchlist")
        self.assertIn("Cleared your watchlist", out)
        self.assertEqual(s.watchlist, [])
        self.assertIn("already empty", self._say(s, "clear my watchlist"))

    def test_named_unknown_synonyms_clarify_never_guess(self):
        for phrase in ("dump BananaCoin", "keep tabs on BananaCoin",
                       "follow BananaCoin", "delete BananaCoin"):
            s = self._primed()
            self._say(s, "watch it")
            out = self._say(s, phrase)
            self.assertIn("will not guess", out, phrase)
            self.assertEqual([e["name"] for e in s.watchlist],
                             ["Weird Cat"], phrase)


class CoinGeckoFallbackTests(unittest.TestCase):
    """Dec 29: Analyst key expires Dec 31. Chain must be Pro ->
    Demo -> labelled fixture, never a fake live verdict."""

    WEIRDCAT = verdict.ALIASES["weird cat"]
    OTHER = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"  # USDC mint

    def _sidecar(self, name="Weird Cat", errors=(), price=0.001, liq=5000):
        return {"name": name, "errors": list(errors), "facts": [
            {"key": "price_usd", "raw": price},
            {"key": "liquidity_usd", "raw": liq}]}

    def _degraded(self):
        # Exactly the simulated expired-key shape (Dec 29): unknown,
        # no price/liquidity, endpoint errors.
        return self._sidecar(name="unknown", price=None, liq=None,
                             errors=["info: CoinGecko API error 401"])

    def setUp(self):
        verdict._tier_cooldown_until.clear()
        self._saved = {k: os.environ.get(k) for k in
                       ("COINGECKO_API_KEY", "COINGECKO_DEMO_API_KEY")}
        os.environ["COINGECKO_API_KEY"] = "pro-test"
        os.environ["COINGECKO_DEMO_API_KEY"] = "demo-test"

    def tearDown(self):
        verdict._tier_cooldown_until.clear()
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_expired_pro_falls_to_live_demo(self):
        calls = []
        def runner(addr, fixtures, tier):
            calls.append((fixtures, tier))
            return self._degraded() if tier == "pro" else self._sidecar()
        sidecar, mode, reason = verdict._run_chain(
            self.WEIRDCAT, "live", runner=runner)
        self.assertEqual(mode, "live-demo")
        self.assertIn("live-pro", reason)
        self.assertEqual(calls, [(False, "pro"), (False, "demo")])

    def test_both_tiers_dead_falls_to_labelled_fixture(self):
        def runner(addr, fixtures, tier):
            if fixtures:
                return self._sidecar()
            raise RuntimeError("key rejected")
        sidecar, mode, reason = verdict._run_chain(
            self.WEIRDCAT, "live", runner=runner)
        self.assertEqual(mode, "fixture-fallback")
        self.assertIn("live-pro", reason)
        self.assertIn("live-demo", reason)

    def test_non_demo_token_no_fixture_honest_refusal(self):
        def runner(addr, fixtures, tier):
            return self._degraded()
        with self.assertRaises(RuntimeError):
            verdict._run_chain(self.OTHER, "live", runner=runner)

    def test_failed_tier_skipped_on_next_token(self):
        # Pass 13: expired Analyst key must not be retried (and its
        # latency paid) on every uncached token check.
        calls = []
        def runner(addr, fixtures, tier):
            calls.append(tier)
            return self._degraded() if tier == "pro" else self._sidecar()
        verdict._run_chain(self.WEIRDCAT, "live", runner=runner)
        self.assertEqual(calls, ["pro", "demo"])
        calls.clear()
        _sidecar, mode, reason = verdict._run_chain(
            verdict.ALIASES["solana"], "live", runner=runner)
        self.assertEqual(mode, "live-demo")
        self.assertEqual(calls, ["demo"])  # pro skipped, not retried
        self.assertIn("cooldown", reason)

    def test_cooldown_expiry_retries_tier(self):
        verdict._mark_tier_failed("pro")
        self.assertTrue(verdict._tier_in_cooldown("pro"))
        verdict._tier_cooldown_until["pro"] = 0  # long past
        self.assertFalse(verdict._tier_in_cooldown("pro"))
        self.assertNotIn("pro", verdict._tier_cooldown_until)

    def test_cooled_sole_tier_still_tried_for_non_demo(self):
        # Cooldown must never remove the last live path for a token
        # with no fixture fallback.
        os.environ.pop("COINGECKO_DEMO_API_KEY")
        verdict._mark_tier_failed("pro")
        calls = []
        def runner(addr, fixtures, tier):
            calls.append(tier)
            return self._sidecar(name="USDC")
        _sidecar, mode, _reason = verdict._run_chain(
            self.OTHER, "live", runner=runner)
        self.assertEqual(mode, "live-pro")
        self.assertEqual(calls, ["pro"])
        self.assertFalse(verdict._tier_in_cooldown("pro"))  # cleared

    def test_named_partial_live_not_degraded(self):
        sidecar = self._sidecar(errors=["holders: 429"], liq=None)
        self.assertFalse(verdict._is_degraded(sidecar))
        self.assertTrue(verdict._is_degraded(self._degraded()))

    def test_configured_mode_names_tiers_not_keys(self):
        label = verdict.configured_data_mode()
        self.assertEqual(label, "live-pro+live-demo+fixture-fallback")
        self.assertNotIn("test", label)
        os.environ.pop("COINGECKO_DEMO_API_KEY")
        self.assertEqual(verdict.configured_data_mode(),
                         "live-pro+fixture-fallback")

    def test_demo_tier_host_and_header_bound(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                               / "coingecko-agent"))
        from app.client import LiveClient
        demo = LiveClient(api_key="x", tier="demo")
        self.assertEqual(demo.base_url, "https://api.coingecko.com/api/v3")
        self.assertEqual(demo._header, "x-cg-demo-api-key")
        pro = LiveClient(api_key="x", tier="pro")
        self.assertEqual(pro.base_url,
                         "https://pro-api.coingecko.com/api/v3")
        self.assertEqual(pro._header, "x-cg-pro-api-key")

    def test_fixture_verdict_labelled_not_live(self):
        r = verdict.get_verdict("Weird Cat", mode="fixture")
        self.assertEqual(r["data_mode"], "fixture")
        self.assertFalse(r["fallback"])
        self.assertIn("captured demo data, not live numbers",
                      r["spoken_script"])


class ActLabellingTests(unittest.TestCase):
    """Dec 31 pass 11: the act layer labels its data source like the
    verdict does. Before: a fixture exit quote claimed "current
    liquidity" and watch said "right now" on captured numbers."""

    def _say(self, s, text):
        return spoken(s.handle_message(
            {"type": "prompt", "voicePrompt": text}))

    def _session(self, mode):
        def fake(q):
            return {"verdict": "FAIL", "score": 21, "name": "Weird Cat",
                    "needs_clarification": False, "data_mode": mode,
                    "numbers": {"exit_impact_500_pct": 30.5},
                    "spoken_script": "Fail. Weird Cat scores 21."}
        cfg = fraud.FraudConfig(environ={
            "HOTLINE_DAILY_CALL_CAP": "1000",
            "HOTLINE_CALLS_PER_NUMBER_PER_HOUR": "1000"})
        s = relay_server.RelaySession(
            guard=fraud.FraudGuard(config=cfg),
            llm=llm_chain.LLMChain(environ={}), verdict_fn=fake)
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        return s

    def test_captured_exit_and_watch_labelled_not_live(self):
        for mode in ("fixture", "fixture-fallback"):
            s = make_session() if mode == "fixture" else \
                self._session(mode)
            out = self._say(s, "exit quote for Weird Cat")
            self.assertIn("captured demo data, not live numbers", out)
            self.assertNotIn("current liquidity", out)
            out = self._say(s, "watch Weird Cat")
            self.assertIn("captured demo data, not live numbers", out)
            self.assertNotIn("right now", out)

    def test_live_exit_and_watch_keep_current_wording(self):
        s = self._session("live-pro")
        self.assertIn("current liquidity",
                      self._say(s, "exit quote for Weird Cat"))
        self.assertIn("right now", self._say(s, "watch Weird Cat"))

    def test_unknown_mode_never_claims_live(self):
        s = self._session("unavailable")
        out = self._say(s, "exit quote for Weird Cat")
        self.assertNotIn("current liquidity", out)
        self.assertIn("last check", out)
        out = self._say(s, "watch Weird Cat")
        self.assertNotIn("right now", out)


class JudgeDoorTests(unittest.TestCase):
    """Pass 12: landing page judge path + HEAD/favicon probes."""

    def _serve(self):
        import threading
        import urllib.request
        server = relay_server.HotlineServer(
            ("127.0.0.1", 0), relay_server.Handler,
            guard=fraud.FraudGuard(config=fraud.FraudConfig(environ={})),
            llm=llm_chain.LLMChain(environ={}))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, urllib.request

    def test_landing_page_one_tap_and_no_dev_copy(self):
        server, urllib_request = self._serve()
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        with urllib_request.urlopen(url, timeout=5) as res:
            page = res.read().decode()
            self.assertEqual(res.headers.get("X-Content-Type-Options"),
                             "nosniff")
        for chip in ("check Weird Cat", "check Solana", "exit quote",
                     "watch it"):
            self.assertIn(f'data-msg="{chip}"', page)
        self.assertIn("labelled captured demo data", page)
        self.assertNotIn("relay_server.py", page)
        self.assertNotIn("judge/demo fallback", page)

    def test_head_and_favicon_do_not_501_or_404(self):
        server, urllib_request = self._serve()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        for path in ("/", "/health"):
            req = urllib_request.Request(base + path, method="HEAD")
            with urllib_request.urlopen(req, timeout=5) as res:
                self.assertEqual(res.status, 200)
        with urllib_request.urlopen(base + "/favicon.ico",
                                    timeout=5) as res:
            self.assertEqual(res.status, 204)


class AdaptionReviewTests(unittest.TestCase):
    """Jan 1 Adaption (GLM-5.2 + DeepSeek) review regressions."""

    def _say(self, s, text):
        return spoken(s.handle_message(
            {"type": "prompt", "voicePrompt": text, "last": True}))

    def _primed_watch(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self._say(s, "check Weird Cat")
        self._say(s, "watch it")
        self._say(s, "check Ant")
        self._say(s, "watch it")
        return s

    def test_except_scope_never_removes_excepted_token(self):
        for phrase in ("clear watchlist except Ant",
                       "unwatch all, not Ant",
                       "clear my watchlist but not Weird Cat"):
            self.assertEqual(
                llm_chain.parse_intent_rule(phrase)["intent"],
                "unknown", phrase)
            s = self._primed_watch()
            self._say(s, phrase)
            self.assertEqual(len(s.watchlist), 2, phrase)

    def test_unwatch_all_clears_list(self):
        self.assertEqual(
            llm_chain.parse_intent_rule("unwatch all")["intent"],
            "clear_watchlist")
        s = self._primed_watch()
        out = self._say(s, "unwatch all")
        self.assertIn("Cleared your watchlist", out)
        self.assertEqual(s.watchlist, [])

    def test_mixed_confirmation_is_not_yes(self):
        for phrase in ("yeah nah", "no, yes"):
            self.assertEqual(
                llm_chain.parse_intent_rule(phrase)["intent"],
                "unknown", phrase)
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self.assertIn("Did you mean Weird Cat",
                      self._say(s, "check weirdcattt"))
        out = self._say(s, "yeah nah")
        self.assertIn("Was that yes or no", out)
        self.assertIsNotNone(s.pending_candidate)
        self.assertIn("Fail. Weird Cat", self._say(s, "yes"))

    def test_stale_candidate_cleared_by_new_request(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self._say(s, "check weirdcattt")
        self.assertIsNotNone(s.pending_candidate)
        self._say(s, "help")
        self.assertIsNone(s.pending_candidate)

    def test_ants_mishearing_resolves(self):
        self.assertEqual(verdict.resolve_token("check ants")[1],
                         "mishearing")

    def test_rephrase_must_keep_advice_and_numbers(self):
        original = ("Pass. Solana scores 92 out of 100. "
                    "This is a risk screen, not financial advice.")
        self.assertFalse(llm_chain.validate_rephrase(
            original, "Pass. Solana scores 92 out of 100.", "Pass"))
        self.assertFalse(llm_chain.validate_rephrase(
            original,
            "Pass. Solana scores 92. Not financial advice.", "Pass"))
        self.assertFalse(llm_chain.validate_rephrase(
            original,
            "Password. Solana scores 92 out of 100. "
            "Not financial advice.", "Pass"))

    def test_watchlist_identity_by_address_not_name(self):
        results = [
            {"verdict": "PASS", "score": 92, "name": "Solana",
             "token_address": "ADDR1", "needs_clarification": False,
             "numbers": {},
             "spoken_script": "Pass. Solana scores 92 out of 100. "
                              "Not financial advice."},
            {"verdict": "CAUTION", "score": 55,
             "name": "Wrapped SOL", "token_address": "ADDR1",
             "needs_clarification": False, "numbers": {},
             "spoken_script": "Caution. Wrapped SOL scores 55 out "
                              "of 100. Not financial advice."},
        ]
        cfg = fraud.FraudConfig(environ={
            "HOTLINE_DAILY_CALL_CAP": "1000",
            "HOTLINE_CALLS_PER_NUMBER_PER_HOUR": "1000"})
        s = relay_server.RelaySession(
            guard=fraud.FraudGuard(config=cfg),
            llm=llm_chain.LLMChain(environ={}),
            verdict_fn=lambda q: results.pop(0))
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        self.assertIn("Watching Solana", self._say(s, "watch Solana"))
        out = self._say(s, "check Solana")
        self.assertIn("Alert. Solana changed from Pass to Caution", out)

    def test_chat_does_not_consume_call_daily_cap(self):
        cfg = fraud.FraudConfig(environ={
            "HOTLINE_DAILY_CALL_CAP": "1",
            "HOTLINE_CHAT_DAILY_CAP": "5",
            "HOTLINE_CALLS_PER_NUMBER_PER_HOUR": "100",
            "HOTLINE_CALLS_PER_IP_PER_HOUR": "100"})
        guard = fraud.FraudGuard(config=cfg)
        for i in range(5):
            self.assertTrue(guard.check_call(
                caller_id=f"chat:s{i}", ip="1.2.3.4",
                channel="chat")[0])
        self.assertFalse(guard.check_call(
            caller_id="chat:s6", ip="1.2.3.4", channel="chat")[0])
        # Phone cap untouched by chat traffic.
        self.assertTrue(guard.check_call(
            caller_id="+919999999999")[0])

    def test_ws_fragmented_frame_fin_bit(self):
        mask = b"\x01\x02\x03\x04"
        def frame(first_byte, payload):
            masked = bytes(b ^ mask[i % 4]
                           for i, b in enumerate(payload))
            return bytes([first_byte, 0x80 | len(payload)]) + mask + masked
        fin, opcode, payload, _ = relay_server.ws_decode_frame_full(
            frame(0x01, b'{"type":'))
        self.assertFalse(fin)
        self.assertEqual(opcode, 0x1)
        fin, opcode, payload, _ = relay_server.ws_decode_frame_full(
            frame(0x80, b'"help"}'))
        self.assertTrue(fin)
        self.assertEqual(opcode, 0x0)

    def test_chat_non_dict_payload_is_400_not_crash(self):
        import threading
        import urllib.error
        import urllib.request
        server = relay_server.HotlineServer(
            ("127.0.0.1", 0), relay_server.Handler,
            guard=fraud.FraudGuard(config=fraud.FraudConfig(environ={})),
            llm=llm_chain.LLMChain(environ={}))
        thread = threading.Thread(target=server.serve_forever,
                                  daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/chat"
            for body in (b"[]", b"null", b'{"message": ["x"]}'):
                req = urllib.request.Request(
                    url, data=body,
                    headers={"Content-Type": "application/json"})
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400, body)
            # Server still answers normally afterwards.
            req = urllib.request.Request(
                url, data=json.dumps(
                    {"message": "check Weird Cat",
                     "session_id": "after-bad"}).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as res:
                self.assertEqual(res.status, 200)
                self.assertIn("Weird Cat",
                              json.loads(res.read())["reply"])
        finally:
            server.shutdown()
            server.server_close()


class MultiIntentTests(unittest.TestCase):
    """Jan 2 pass 15: compound asks run every clause, in order."""

    def _say(self, s, text):
        return spoken(s.handle_message(
            {"type": "prompt", "voicePrompt": text, "last": True}))

    def _session(self):
        s = make_session()
        s.handle_message({"type": "setup", "callSid": "CA1",
                          "from": "+919999999999"})
        return s

    def test_check_and_watch_speaks_verdict_then_watches(self):
        s = self._session()
        out = self._say(s, "check Weird Cat and watch it")
        self.assertIn("Fail. Weird Cat scores 21", out)
        self.assertIn("Watching Weird Cat", out)
        self.assertEqual([w["name"] for w in s.watchlist],
                         ["Weird Cat"])

    def test_check_and_exit_quote_both_spoken(self):
        s = self._session()
        out = self._say(s, "check Weird Cat and give me an exit quote")
        self.assertIn("Fail. Weird Cat scores 21", out)
        self.assertIn("Exit quote for Weird Cat", out)
        self.assertIn("30.5 percent", out)

    def test_exit_quote_and_watch_both_done(self):
        s = self._session()
        out = self._say(s, "exit quote for Weird Cat and watch it")
        self.assertIn("Exit quote for Weird Cat", out)
        self.assertIn("Watching Weird Cat", out)
        self.assertEqual(len(s.watchlist), 1)

    def test_watch_named_and_check_other(self):
        s = self._session()
        out = self._say(s, "watch Weird Cat and check Solana")
        self.assertIn("Watching Weird Cat", out)
        self.assertIn("Pass.", out)
        self.assertEqual([w["name"] for w in s.watchlist],
                         ["Weird Cat"])

    def test_two_checks_and_bare_name_inherits_watch(self):
        s = self._session()
        out = self._say(s, "check Weird Cat and Solana")
        self.assertIn("Fail. Weird Cat", out)
        self.assertIn("Pass.", out)
        s = self._session()
        self._say(s, "watch Solana and Weird Cat")
        self.assertEqual(len(s.watchlist), 2)

    def test_negated_clause_falls_back_to_guards(self):
        s = self._session()
        out = self._say(s, "check Weird Cat and don't watch it")
        self.assertIn("Fail. Weird Cat", out)
        self.assertEqual(s.watchlist, [])
        s = self._session()
        self._say(s, "check Ant")
        self._say(s, "watch it")
        self._say(s, "clear watchlist except Ant and check Solana")
        self.assertEqual(len(s.watchlist), 1)

    def test_compound_goodbye_ends_after_verdict(self):
        s = self._session()
        out = self._say(s, "check Ant and goodbye")
        self.assertIn("Fail.", out)
        self.assertIn("Goodbye", out)
        self.assertTrue(s.ended)

    def test_more_than_three_clauses_asks_to_split(self):
        s = self._session()
        out = self._say(
            s, "check Solana and Weird Cat and Ant and Funny Money")
        self.assertIn("up to three things at a time", out)
        self.assertEqual(s.watchlist, [])
