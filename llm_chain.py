#!/usr/bin/env python3
"""LLM provider chain with deterministic fallback. Stdlib only (urllib).

Failover order: NVIDIA NIM -> Groq -> Gemini, all through their
OpenAI-compatible chat endpoints. Keys come from the environment only
(NVIDIA_API_KEY, GROQ_API_KEY, GEMINI_API_KEY); models/endpoints are
env-overridable because free-tier catalogues change.

Hard rule: the LLM only extracts intent or rephrases. Verdict numbers
always come from the deterministic engine in verdict.py. A rephrase
that changes the verdict word or any number is discarded.
With zero keys (or all providers down) the rule-based intent parser
below keeps the hotline fully working.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request

from verdict import ADDRESS_RE, fuzzy_candidate, resolve_token

PROVIDERS = [
    {   # NVIDIA NIM (OpenAI-compatible)
        "name": "nvidia",
        "key_env": "NVIDIA_API_KEY",
        "base_url_env": "NVIDIA_BASE_URL",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model_env": "NVIDIA_MODEL",
        "model": "meta/llama-3.1-8b-instruct",
    },
    {   # Groq (OpenAI-compatible)
        "name": "groq",
        "key_env": "GROQ_API_KEY",
        "base_url_env": "GROQ_BASE_URL",
        "base_url": "https://api.groq.com/openai/v1",
        "model_env": "GROQ_MODEL",
        "model": "llama-3.1-8b-instant",
    },
    {   # Gemini (OpenAI-compatible endpoint)
        "name": "gemini",
        "key_env": "GEMINI_API_KEY",
        "base_url_env": "GEMINI_BASE_URL",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model_env": "GEMINI_MODEL",
        "model": "gemini-2.0-flash",
    },
]

_YES = {"yes", "yeah", "yep", "sure", "ok", "okay", "please", "go ahead"}
_NO = {"no", "nope", "nah", "not now"}
_REPEAT = ("repeat", "say that again", "say it again", "come again",
           "what was that", "pardon")
_HELP = ("help", "what can you do", "options", "menu", "how does this work")
_BYE = ("goodbye", "bye", "hang up", "end call", "that is all", "thats all",
        "that's all", "no thanks", "no thank you")


def parse_intent_rule(text):
    """Deterministic intent parser. Returns dict with intent in
    {check_token, exit_quote, watch_token, watchlist, unwatch,
    clear_watchlist, yes, no, repeat, help, goodbye, unknown}."""
    raw = (text or "").strip()
    low = re.sub(r"[^a-z0-9 ]+", " ", raw.lower()).strip()
    # Guards first (Dec 27 act-guard pass): never act on a reading the
    # caller negated or did not ask for. "Exit this call" ends the
    # call, it is not an exit quote; "don't stop watching" keeps the
    # watch; a negated act verb ("don't watch X") clarifies instead
    # of doing the opposite, unless a positive instruction follows
    # ("don't sell me anything, check Weird Cat" checks).
    if re.search(r"\b(exit|leave|end|finish|close)\b.*\b(call|hotline|"
                 r"conversation)\b", low) or \
            re.search(r"\bexit\b.*\bgoodbye\b", low):
        return {"intent": "goodbye", "token_query": None, "source": "rule"}
    if re.search(r"\b(don t|do not|never)\s+(stop|remove|unwatch|"
                 r"unfollow|delete|clear)\b", low):
        return {"intent": "watchlist", "token_query": None, "source": "rule"}
    # Scope exceptions (Jan 1 Adaption review): "clear watchlist
    # except Ant" / "unwatch all, not Ant" must never remove the
    # excepted token, which is what the plain unwatch rule did.
    # Clarify instead of doing the opposite of what was asked.
    if re.search(r"\b(clear|delete|empty|wipe|unwatch|unfollow|"
                 r"remove|stop watching|stop tracking)\b.*"
                 r"\b(except|but not|not)\b", low):
        return {"intent": "unknown", "token_query": None, "source": "rule"}
    # "unwatch all" means clear the list, not just the last token.
    if re.search(r"\b(unwatch|unfollow|remove|stop watching|"
                 r"stop tracking)\s+(all|everything)\b", low):
        return {"intent": "clear_watchlist", "token_query": None,
                "source": "rule"}
    negated = re.search(
        r"\b(don t|do not|never)\s+(watch|track|monitor|alert|sell|exit|"
        r"check|dump|follow)\b", low)
    if negated:
        verb = negated.group(2)
        if verb != "check" and re.search(r"\bcheck\b", low) \
                and resolve_token(raw)[0]:
            return {"intent": "check_token", "token_query": raw,
                    "source": "rule"}
        if verb in ("exit", "sell", "dump") and \
                re.search(r"\b(watch|track|monitor|follow)\b", low) and \
                not re.search(r"\bwatch out\b", low):
            return {"intent": "watch_token", "token_query": raw,
                    "source": "rule"}
        if verb in ("watch", "track", "monitor", "alert", "follow") and \
                re.search(r"\b(exit|sell|dump)\b", low):
            return {"intent": "exit_quote", "token_query": raw,
                    "source": "rule"}
        return {"intent": "unknown", "token_query": None, "source": "rule"}
    # Act layer first: these phrases also contain token names, so they
    # must win over the generic check_token rules below. Order matters
    # (Dec 24 voice-variant pass): the noun "watchlist" must not hijack
    # add/remove phrasings ("add it to my watchlist" adds, "remove X
    # from my watchlist" removes; only a bare list request lists), and
    # "watch out" is a warning, not a watch request.
    # Dec 28 synonym pass: the 5 coverage families left from Dec 27
    # (dump / keep tabs / follow / clear / delete), each guarded so a
    # question about the thing is not read as doing the thing:
    # "dump risk" / "who can dump X" is a check, "follow up on X"
    # rechecks, bare "clear" clarifies.
    if re.search(r"\b(clear|delete|empty|wipe)\b", low) and \
            re.search(r"\b(watch ?list|list|all|everything)\b", low) and \
            not resolve_token(raw)[0]:
        return {"intent": "clear_watchlist", "token_query": None,
                "source": "rule"}
    if re.search(r"\b(stop (watching|tracking|monitoring|following)|"
                 r"unwatch|unfollow|remove|delete|"
                 r"take .+ off|drop .+ from)\b", low) or \
            re.search(r"\bclear\s+(it|that|this)\b", low) or \
            re.search(r"\bclear\b.*\bfrom\b", low) or \
            (re.search(r"\bclear\b", low) and resolve_token(raw)[0]):
        return {"intent": "unwatch", "token_query": raw, "source": "rule"}
    if re.search(r"\b(add|put)\b.*\bwatch ?list\b", low) or \
            re.search(r"\b(keep an eye on|keep tabs on)\b", low):
        return {"intent": "watch_token", "token_query": raw, "source": "rule"}
    if re.search(r"\b(what am i watching|my watch ?list|watchlist|"
                 r"what are you (watching|following)|list my watched|"
                 r"watched tokens)\b", low):
        return {"intent": "watchlist", "token_query": None, "source": "rule"}
    # "dump" as the caller's own exit, not holder-risk talk: an
    # object that is theirs ("dump it/my/all") or a named token,
    # never "dump risk", "a dump", or "who/they can dump".
    dump_exit = re.search(r"\bdump\s+(it|that|this|my|all|everything|"
                          r"them)\b", low) or (
        # "dump <name>" even when the name does not resolve, so the
        # act guard clarifies "will not guess" instead of a generic
        # miss; holder-risk talk ("dump risk", "who can dump",
        # "pump and dump") stays a check.
        re.search(r"\bdump\s+(?!risk\b)[a-z0-9]+\b", low)
        and not re.search(r"\b(a dump|and dump|"
                          r"who|they|someone|anyone|holders?)\b", low))
    if (re.search(r"\b(exit|sell|sold|selling|cash out|get out of)\b", low)
            or dump_exit) \
            and not re.search(r"\bexit (the )?(call|hotline)\b", low):
        return {"intent": "exit_quote", "token_query": raw, "source": "rule"}
    if re.search(r"\b(track|monitor|alert me)\b", low) or \
            (re.search(r"\bfollow\b", low)
             and not re.search(r"\bfollow up\b", low)) or \
            (re.search(r"\bwatch\b", low)
             and not re.search(r"\bwatch out\b", low)):
        return {"intent": "watch_token", "token_query": raw, "source": "rule"}
    # A pasted address or known alias is the strongest signal.
    address, _matched = resolve_token(raw)
    if address:
        return {"intent": "check_token", "token_query": raw, "source": "rule"}
    if ADDRESS_RE.search(raw):
        # Address-shaped but invalid/ambiguous: let verdict clarify.
        return {"intent": "check_token", "token_query": raw, "source": "rule"}
    if any(p in low for p in _REPEAT):
        return {"intent": "repeat", "token_query": None, "source": "rule"}
    if any(p in low for p in _BYE):
        return {"intent": "goodbye", "token_query": None, "source": "rule"}
    if any(p in low for p in _HELP):
        return {"intent": "help", "token_query": None, "source": "rule"}
    # Mixed confirmation ("yeah nah", "no, yes") is ambiguous: never
    # read it as a plain yes/no for a pending candidate.
    _words = set(low.split())
    if _words & {"yes", "yeah", "yep", "sure"} and \
            _words & {"no", "nope", "nah"}:
        return {"intent": "unknown", "token_query": None, "source": "rule"}
    if low in _YES or low.startswith(("yes ", "yeah ", "sure ")):
        return {"intent": "yes", "token_query": None, "source": "rule"}
    if low in _NO or low.startswith("no "):
        return {"intent": "no", "token_query": None, "source": "rule"}
    # "check X" / "what about X" with an unknown name: still a check
    # attempt; verdict.py will clarify rather than guess.
    if re.search(r"\b(check|about|token|coin)\b", low) and len(low.split()) >= 2:
        return {"intent": "check_token", "token_query": raw, "source": "rule"}
    # Bare misheard demo name ("wired cat", "salana"): treat as a
    # check; verdict confirms medium-confidence matches out loud.
    if len(low.split()) <= 4 and fuzzy_candidate(raw):
        return {"intent": "check_token", "token_query": raw, "source": "rule"}
    return {"intent": "unknown", "token_query": None, "source": "rule"}


_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")


def validate_rephrase(original, candidate, verdict_word):
    """Accept an LLM rephrase only if the verdict word survives and
    every number in the candidate already existed in the original."""
    if not candidate or len(candidate) > 500:
        return False
    if re.search(r"[#*_`>\[\]$%]", candidate):
        return False
    if verdict_word and not re.search(
            r"\b" + re.escape(verdict_word.lower()) + r"\b",
            candidate.lower()):
        return False
    # The advice line is part of the honesty contract, not polish.
    if "not financial advice" in original.lower() and \
            "not financial advice" not in candidate.lower():
        return False
    # Numbers must survive exactly: dropping one is changing facts.
    if sorted(_NUMBER_RE.findall(candidate)) != \
            sorted(_NUMBER_RE.findall(original)):
        return False
    return True


class LLMChain:
    def __init__(self, environ=None, timeout=8, cooldown_seconds=60,
                 clock=time.monotonic, opener=None):
        env = environ if environ is not None else os.environ
        self.timeout = timeout
        self.cooldown_seconds = cooldown_seconds
        self.clock = clock
        self._opener = opener or urllib.request.urlopen
        self._cooldown_until = {}
        self.providers = []
        for spec in PROVIDERS:
            key = env.get(spec["key_env"], "").strip()
            if key:
                self.providers.append({
                    "name": spec["name"], "api_key": key,
                    "base_url": env.get(spec["base_url_env"], spec["base_url"]).rstrip("/"),
                    "model": env.get(spec["model_env"], spec["model"]),
                })

    @property
    def available(self):
        return bool(self.providers)

    def _chat_one(self, provider, messages):
        body = json.dumps({
            "model": provider["model"], "messages": messages,
            "temperature": 0, "max_tokens": 220,
        }).encode()
        req = urllib.request.Request(
            provider["base_url"] + "/chat/completions", data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {provider['api_key']}"})
        with self._opener(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return data["choices"][0]["message"]["content"].strip()

    def chat(self, messages):
        """Try providers in order; cool down failures. None if all fail
        or no keys are configured (the normal $0/demo state)."""
        for provider in self.providers:
            if self.clock() < self._cooldown_until.get(provider["name"], 0):
                continue
            try:
                return self._chat_one(provider, messages)
            except Exception:
                # Circuit-breaker-ish: skip this provider for a while.
                self._cooldown_until[provider["name"]] = (
                    self.clock() + self.cooldown_seconds)
                continue
        return None

    def extract_intent(self, text):
        """Rule parser first (free, deterministic); LLM only for text
        the rules cannot classify; rule result is the fallback."""
        rule = parse_intent_rule(text)
        if rule["intent"] != "unknown" or not self.available:
            return rule
        reply = self.chat([
            {"role": "system", "content":
             "Classify the caller's intent for a token-risk hotline. "
             "Reply with JSON only: {\"intent\": one of check_token, yes, "
             "no, repeat, help, goodbye, unknown, \"token_query\": string "
             "or null}. Never invent a token name or address."},
            {"role": "user", "content": (text or "")[:500]},
        ])
        if reply:
            try:
                parsed = json.loads(reply)
                if parsed.get("intent") in ("check_token", "yes", "no",
                                             "repeat", "help", "goodbye",
                                             "unknown"):
                    token_query = parsed.get("token_query")
                    if token_query is not None and \
                            not isinstance(token_query, str):
                        token_query = None
                    return {"intent": parsed["intent"],
                            "token_query": token_query,
                            "source": "llm"}
            except (ValueError, AttributeError):
                pass
        return rule

    def rephrase_verdict(self, spoken_script, verdict_word):
        """Optional LLM polish; deterministic script wins on any doubt."""
        if not self.available:
            return spoken_script
        reply = self.chat([
            {"role": "system", "content":
             "Rephrase this spoken token-risk verdict in one friendly "
             "voice. Keep the verdict word exactly. Do not add, remove, "
             "or change any number. Do not invent facts. No symbols or "
             "markdown. Keep the not financial advice line."},
            {"role": "user", "content": spoken_script},
        ])
        if reply and validate_rephrase(spoken_script, reply, verdict_word):
            return reply
        return spoken_script
