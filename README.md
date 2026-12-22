# Token Risk Hotline — Twilio Voice AI Hackathon core

Call (or chat with) a hotline, name a Solana token, and hear a
deterministic **PASS / CAUTION / FAIL** verdict with the auditable
numbers behind it. Built for the Twilio Voice AI Hackathon
(deadline 26 Jan 2027, 01:00 IST).

**Status: text-only core, $0 spent.** No Twilio account actions, calls,
or purchases have been made. The promo code is still pending; the
text-chat door works today in fixture mode, and the voice path is a
skeleton ready to wire the day the promo lands.

## Architecture

```
caller ──PSTN──▶ Twilio number ──POST /twiml──▶ ConversationRelay TwiML
                                                      │ wss
judge ──browser──▶ browser_call.html ──POST /chat──▶ relay_server.py
                                                      │
                                          RelaySession (per-call state)
                                           ├─ fraud.py      rate/duration caps
                                           ├─ llm_chain.py  intent + rephrase
                                           └─ verdict.py    deterministic engine
                                                  │
                                     vendored CoinGecko agent in
                                     ./coingecko-agent (imported):
                                     app.memo / app.fetch / app.rubric.score
```

- `verdict.py` — wraps the CoinGecko agent vendored into this repo at
  `coingecko-agent/` (minimal copy: `app/{memo,fetch,rubric,client,chain}.py`
  + demo-token fixtures, so the repo deploys standalone; override the
  location with `COINGECKO_AGENT_DIR`).
  Alias map for demo tokens (Solana/wSOL PASS 92, Funny Money CAUTION 60,
  Weird Cat FAIL 21, Ant FAIL 58), Solana base58 address validation
  (32–44 chars + 32-byte decode via the agent), structured result
  `{verdict, score, top_reasons, numbers, spoken_script}`.
  Spoken script: verdict first, ≤3 numbers, no symbols/markdown,
  ends with "not financial advice". Unknown/ambiguous token →
  clarification prompt; it never guesses.
- `relay_server.py` — stdlib-only server, one port: `POST /twiml`
  (ConversationRelay TwiML, wss URL from env), `WS /relay`
  (hand-rolled RFC 6455 framing; handles setup/prompt/interrupt/dtmf/
  error, streams sentence-by-sentence `text` tokens, `language` and
  `end` messages), `POST /chat` (judge/demo fallback, no telephony),
  `GET /token` (501 stub until promo upgrade), `GET /health`,
  `GET /` (browser page). Session state per call, turn cap, idle
  timeout. `X-Twilio-Signature` HMAC-SHA1 validation when
  `TWILIO_AUTH_TOKEN` is set.
- `llm_chain.py` — NVIDIA NIM → Groq → Gemini failover over
  OpenAI-compatible endpoints via urllib, keys from env only, timeouts
  + cooldown circuit breaker. Rule-based intent parser (address/symbol,
  yes/no, repeat, help, goodbye) runs first and is the fallback, so the
  hotline works with **zero LLM keys**. The LLM only extracts intent or
  rephrases; verdict numbers always come from the deterministic engine,
  and a rephrase that changes the verdict word or any number is discarded.
- `fraud.py` — per-number and per-IP rate limits, daily usage cap,
  max turns/duration, input length cap, blocked premium-rate prefixes,
  structured JSON logs with hashed caller ids (no raw numbers, no secrets).
- `browser_call.html` — working text-chat section (`/chat`) plus the
  Voice JS SDK browser-call skeleton, clearly marked as needing a
  Twilio API key/secret + TwiML App after the promo upgrade.

**Dependencies: Python 3.12 stdlib only.** Optional, not installed and
not required: `websockets`/`flask` could replace the hand-rolled
framing/HTTP later; session logic would not change. Do not pip install
for the core.

## Run it (today, $0, no keys)

```bash
cd ~/workspace/twilio-hotline
python3 verdict.py "Weird Cat" --fixture     # one verdict as JSON
python3 relay_server.py                      # http://localhost:8080
# open http://localhost:8080 and chat: "check Solana"
python3 -m unittest discover -s tests -v     # 21 tests, fixture mode
```

Fixture mode is the default and needs no key and no network. Live mode
activates only when `COINGECKO_API_KEY` is set (CoinGecko Pro API +
Solana RPC via the existing agent; note that key's plan/expiry is
managed outside this repo).

## Environment variables

| Var | Purpose | Default |
|---|---|---|
| `COINGECKO_API_KEY` | enables live verdict mode | unset = fixture |
| `COINGECKO_AGENT_DIR` | path to CoinGecko agent checkout (override only) | `./coingecko-agent` (vendored in this repo) |
| `NVIDIA_API_KEY` / `GROQ_API_KEY` / `GEMINI_API_KEY` | LLM chain (all optional) | unset = rule parser only |
| `NVIDIA_MODEL` / `GROQ_MODEL` / `GEMINI_MODEL` (+ `*_BASE_URL`) | model/endpoint overrides | see `llm_chain.py` |
| `PORT` / `HOTLINE_HOST` | server bind | `8080` / `0.0.0.0` |
| `HOTLINE_WSS_URL` | public `wss://…/relay` URL put in TwiML | derived from Host header |
| `HOTLINE_PUBLIC_URL` | public base URL for signature validation | unset |
| `TWILIO_AUTH_TOKEN` | enables `X-Twilio-Signature` checks on `/twiml` | unset = checks off (dev only) |
| `HOTLINE_MAX_TURNS` / `HOTLINE_MAX_CALL_SECONDS` / `HOTLINE_IDLE_TIMEOUT_SECONDS` | per-call caps | 12 / 300 / 45 |
| `HOTLINE_MAX_INPUT_CHARS` | caller input cap | 500 |
| `HOTLINE_CALLS_PER_NUMBER_PER_HOUR` / `HOTLINE_CALLS_PER_IP_PER_HOUR` | rate limits | 6 / 30 |
| `HOTLINE_DAILY_CALL_CAP` | hard daily cap protecting promo credit | 200 |
| `HOTLINE_BLOCKED_PREFIXES` | comma-separated blocked (premium) prefixes, or `none` | `+1900,+1976,+449,+882,+979` |
| `HOTLINE_LOG_HASH_SALT` | salt for hashed caller ids in logs | `hotline` |

Never commit real keys; `.gitignore` covers `.env*`.

## When the promo code arrives (wiring checklist)

1. Redeem promo, upgrade the Twilio account (this is the step that
   unlocks buying a number and Conversation Relay). Confirm the
   credit balance before anything else.
2. Deploy this server somewhere with a public HTTPS/WSS endpoint
   (any $0 host that allows WebSockets); set `HOTLINE_WSS_URL`,
   `HOTLINE_PUBLIC_URL`, `TWILIO_AUTH_TOKEN`.
3. Buy **one** voice number; set its voice webhook to
   `POST https://<host>/twiml`. Verify ConversationRelay TwiML
   attributes and Relay message shapes against current Twilio docs —
   the skeleton is protocol-shaped but **untested live**.
4. Make a real test call: greeting → "check Weird Cat" → FAIL verdict
   → DTMF 1 repeat → goodbye. Watch JSON logs (hashed caller only).
5. Browser door: create API key/secret + TwiML App (voice URL =
   `/twiml`), implement real `/token` JWT minting server-side, pin the
   current Voice JS SDK release in `browser_call.html`, enable buttons.
6. Set fraud caps for launch day (`HOTLINE_DAILY_CALL_CAP` sized to
   the credit you are willing to burn; keep $3 reserve, see below).
7. Decide fixture vs live verdicts for judging: live needs
   `COINGECKO_API_KEY` valid on judging day; fixture demo tokens are
   the zero-risk fallback and are labelled demo data in the greeting
   flow. Never present fixture numbers as live.

## Cost model

Planning figure: **$0.0785/min all-in** (voice + Conversation Relay
STT/TTS, to re-verify against the account's actual pricing at wiring
time). A 2-minute call ≈ $0.16. Reserve **$3** untouched (≈38 minutes
of talk time) for judging-day calls and the demo video; size
`HOTLINE_DAILY_CALL_CAP` so worst-case abuse cannot eat the reserve:
e.g. cap 50 calls/day × 5 min max × $0.0785 ≈ $19.63 worst case —
tighten turns/duration first if credit is smaller. Text chat and
fixture mode cost $0. LLM chain is optional and free-tier; the hotline
must never depend on it.

## Fraud hardening (already in code)

Per-number (6/hr) and per-IP (30/hr) rate limits, daily hard cap,
12-turn / 5-minute / 45s-idle call caps, 500-char input cap, blocked
premium-rate prefixes, signature validation stub for `/twiml`,
hashed-caller JSON logging with secret/PII fields stripped, frame-size
cap on the WebSocket. Before public launch also: put the server behind
HTTPS/WSS only, set a real `HOTLINE_LOG_HASH_SALT`, and alert on
`call_daily_cap` log events.

## Submission checklist

- [ ] Repo public with licence file present (MIT `LICENSE` included —
      confirm copyright holder before publishing)
- [ ] README with architecture + how to run (this file)
- [ ] Demo video **< 3 minutes**, live phone call in the **first 15
      seconds**, verdict audible, numbers shown
- [ ] Working phone number **and** browser door (chat at minimum;
      Voice SDK call if wired) for judges
- [ ] Devpost entry: problem, deterministic-engine differentiator
      (LLM never invents numbers), Twilio products used
      (Voice, Conversation Relay, Voice JS SDK)
- [ ] Eligibility/rules re-checked on the live hackathon page before
      submitting; deadline 26 Jan 2027 01:00 IST
- [ ] No secrets in repo history; keys only in host env vars

## Blockers / untested paths

- **Promo code pending** — no number, no Relay, no browser calling
  until the account upgrade it enables. Nothing here spends money.
- **Untested live:** Conversation Relay protocol against real Twilio
  (message/attribute shapes are from the documented protocol shape,
  not a live call), Voice JS SDK page, `/token` minting (501 stub),
  LLM providers (no keys used; endpoints/models env-overridable),
  live CoinGecko mode through this wrapper (agent's live mode itself
  was proven in its own project; this wrapper defaults to fixtures).
- WebSocket fragmentation: Relay sends whole JSON messages; the frame
  loop treats each text frame as one message (FIN-bit reassembly is
  simplified). Revisit if a live call shows fragmented frames.
- Spoken token names come from CoinGecko metadata; odd names may read
  awkwardly in TTS. Alias-map demo tokens are the safe demo path.
