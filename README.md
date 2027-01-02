# Token Risk Hotline — Twilio Voice AI Hackathon core

Call (or chat with) a hotline, name a Solana token, and hear a
deterministic **PASS / CAUTION / FAIL** verdict with the auditable
numbers behind it. Built for the Twilio Voice AI Hackathon
(official deadline 25 Jan 2027, 5 pm Pacific = 26 Jan 06:30 IST;
internal submit target 26 Jan 01:00 IST). Devpost entry draft:
`SUBMISSION.md` (rules re-verified live 2026-12-25).

**Status: LIVE, build `pass15-multi-intent`.**
https://token-risk-hotline-production.up.railway.app/ — `/health`
reports `browser_call: true` and (verified 2026-12-31)
`verdict_mode: live-pro+live-demo+fixture-fallback` (Demo key
activated by redeploy 2026-12-31): CoinGecko Pro/Analyst first,
free Demo tier second, labelled captured-fixture data final fallback
for demo tokens only (see pass 9 below). A US Twilio number is wired
to `POST /twiml` with signature validation active. The number itself
is shared in the hackathon submission, not this public repo, so promo
credit cannot be drained by scrapers; daily call cap (50 in
production) and the fraud guards below bound worst-case burn, with a
$3 promo reserve kept — noting promo credit itself expires 25 Jan
2027 5 pm Pacific, before February judging, so the text chat door is
the $0 judging fallback. Text chat, browser call, and phone call all
reach the same agent.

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
  `GET /token` (Voice JS SDK access token: HS256 JWT minted
  stdlib-only, 1h TTL, random identity per session, per-IP rate
  limit, 501 listing missing env when unconfigured), `GET /health`,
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
- `browser_call.html` — working text-chat section (`/chat`) plus
  browser voice calling via the Twilio Voice JS SDK 2.19.2 (pinned;
  2.x is no longer on Twilio's own CDN, so it loads from jsDelivr's
  npm mirror). The page fetches `/token`, registers a `Twilio.Device`,
  and `connect()`s to the TwiML App, whose voice URL POSTs `/twiml`
  here — same ConversationRelay agent as the phone number.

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
python3 -m unittest discover -s tests -v     # 77 tests, fixture mode
```

Fixture mode is the default and needs no key and no network. Live mode
activates when a CoinGecko key is set, and tiers chain in order:
`COINGECKO_API_KEY` (Pro/Analyst host) -> `COINGECKO_DEMO_API_KEY`
(free Demo host, `x-cg-demo-api-key`) -> clearly labelled captured
fixture data for the demo tokens. An expired/rejected key therefore
never dead-loops or fakes a live verdict: demo tokens answer from
labelled captured data ("not live numbers" is spoken), and any other
token gets an honest could-not-check. `/health` `verdict_mode` names
the configured chain (e.g. `live-pro+live-demo+fixture-fallback`)
without exposing keys.

## Environment variables

| Var | Purpose | Default |
|---|---|---|
| `COINGECKO_API_KEY` | live Pro/Analyst tier (tried first) | unset = skip tier |
| `COINGECKO_DEMO_API_KEY` | live free Demo tier (tried second) | unset = skip tier; no keys = labelled fixture |
| `COINGECKO_AGENT_DIR` | path to CoinGecko agent checkout (override only) | `./coingecko-agent` (vendored in this repo) |
| `NVIDIA_API_KEY` / `GROQ_API_KEY` / `GEMINI_API_KEY` | LLM chain (all optional) | unset = rule parser only |
| `NVIDIA_MODEL` / `GROQ_MODEL` / `GEMINI_MODEL` (+ `*_BASE_URL`) | model/endpoint overrides | see `llm_chain.py` |
| `PORT` / `HOTLINE_HOST` | server bind | `8080` / `0.0.0.0` |
| `HOTLINE_WSS_URL` | public `wss://…/relay` URL put in TwiML | derived from Host header |
| `HOTLINE_PUBLIC_URL` | public base URL for signature validation | unset |
| `TWILIO_AUTH_TOKEN` | enables `X-Twilio-Signature` checks on `/twiml` | unset = checks off (dev only) |
| `TWILIO_ACCOUNT_SID` | browser-call token `sub` claim | unset = `/token` 501 |
| `TWILIO_API_KEY_SID` | browser-call token `iss`/`jti` (Standard API key) | unset = `/token` 501 |
| `TWILIO_API_KEY_SECRET` | HS256 signing secret for `/token` JWTs | unset = `/token` 501 |
| `TWILIO_TWIML_APP_SID` | TwiML App the browser call connects to | unset = `/token` 501 |
| `HOTLINE_TOKEN_PER_IP_PER_HOUR` | `/token` mint rate limit per IP | 20 |
| `HOTLINE_MAX_TURNS` / `HOTLINE_MAX_CALL_SECONDS` / `HOTLINE_IDLE_TIMEOUT_SECONDS` | per-call caps | 12 / 300 / 45 |
| `HOTLINE_MAX_INPUT_CHARS` | caller input cap | 500 |
| `HOTLINE_CALLS_PER_NUMBER_PER_HOUR` / `HOTLINE_CALLS_PER_IP_PER_HOUR` | rate limits | 6 / 30 |
| `HOTLINE_DAILY_CALL_CAP` | hard daily cap protecting promo credit | 200 (production env: 50) |
| `HOTLINE_CHAT_DAILY_CAP` | separate daily cap for text-chat sessions (never drains the call cap) | 500 |
| `HOTLINE_BLOCKED_PREFIXES` | comma-separated blocked (premium) prefixes, or `none` | `+1900,+1976,+449,+882,+979` |
| `HOTLINE_LOG_HASH_SALT` | salt for hashed caller ids in logs | `hotline` |
| `HOTLINE_VERDICT_CACHE_SECONDS` | verdict cache TTL (judges re-ask demo tokens) | 300 live / 3600 fixture |
| `HOTLINE_WARM_CACHE` | pre-fetch demo verdicts at startup (`0` disables) | `1` |
| `COINGECKO_TIMEOUT_SECONDS` | per-endpoint live fetch timeout | `8` |

Never commit real keys; `.gitignore` covers `.env*`.

## Wiring state (done) and judging funding

Wiring is complete, not a checklist: promo redeemed and account
upgraded, one voice number bought and pointed at `POST /twiml`,
Conversation Relay live, browser door live (Standard API key +
TwiML App configured in host env, `/health` `browser_call: true`),
signature validation active, daily call cap 50 in production. The
number lives only in the Devpost submission, never in this repo.
Two funding facts govern judging (4-16 Feb 2027): promo credit
expires 25 Jan 2027 5 pm Pacific, before judging, so confirm in the
Twilio console whether applied credit survives that date — if not,
the phone/browser-voice doors need an explicit funding decision and
the text chat door is the $0 fallback either way. Verdict data
chains Pro key -> free Demo key -> labelled fixture demo tokens
automatically (pass 9), so no judging-day key decision can dead-loop
the demo; fixture numbers are never presented as live. No card or
spend without the owner's explicit yes.

## Act layer (2026-12-23 pass 3): exit quote + watch

A verdict alone is advice. After any verdict the caller can act:
- **"Exit quote" / "what if I sell Solana"** — deterministic estimate
  of selling about $500 from the liquidity behind the verdict
  (spoken as captured demo data, not live numbers, when it is;
  the engine's
  `exit_impact_500_pct`): fixture Weird Cat ≈ **30.5%** price impact
  vs Wrapped SOL **<0.1%**. Missing liquidity data → the agent says it
  cannot quote and will not guess. Always "an estimate, not a trade"
  + not-financial-advice.
- **"Watch it" / "watch Weird Cat"** — adds the token to a per-call
  watchlist (max 5, nothing stored after the call, no outbound
  messages, no spend). Re-checking a watched token whose verdict
  flipped announces **"Alert. X changed from Caution to Fail"** before
  the fresh verdict. "What am I watching" lists it; "stop watching X"
  removes it.

Pass 4 (2026-12-24, `pass4-voice-act`): voice-variant hardening of
the act intents. A 37-phrasing judge-style set (exit / watch /
watchlist / unwatch + mishearings, driven through a real session)
went **23 pass / 2 clarify / 12 wrong-or-missed → 36 / 1 / 0**. The
biggest gap: the noun "watchlist" hijacked add/remove phrasings
("add it to my watchlist" listed instead of adding; "remove X from
my watchlist" listed instead of removing). Also added: sold / exit
cost / my exit / quote me an exit, keep-an-eye-on, list-my-watched,
stop-tracking, and a "watch out" guard (a warning is not a watch
request). Synthetic TTS→ASR→agent loop for the new intents: 6/6
(`voice-tests/transcripts-act.json`). Judge demo runbook:
`DEMO_SCRIPT.md`.

## Improvement pass 1 (2026-12-23)

Live profiling found verdicts taking 8–10 s (Solana >30 s): sequential
CoinGecko/RPC calls with 30 s timeouts and RPC retries. Fixes, same
deterministic verdicts: all independent fetches now run in parallel,
per-endpoint timeout 8 s, RPC retries trimmed, verdicts cached
(5 min live) with startup warm-up of the demo tokens, and the caller
hears spoken filler ("Checking Weird Cat now…", plus a still-checking
line after 3.5 s) instead of silence. Accent robustness: expanded
Conversation Relay recognition hints, STT mishearing map ("wired cat",
"salana"), high-confidence fuzzy matching, and a "Did you mean…?"
confirmation flow for medium-confidence matches — never a silent
guess. Greeting/help/goodbye polished; setup no longer double-greets
(welcomeGreeting owns it); relay errors recover out loud.

Pass 7 (2026-12-27, `pass7-act-guard`): judge-phrasing audit of the
act/verdict intents — 49 fresh first-time-caller phrasings driven
through a real session went **24 pass / 9 clarify / 16 wrong →
35 / 9 / 5**. Worst class (11 of 16 wrong): the act layer acted on
a token the caller did not name — after checking Weird Cat, "exit
quote for BananaCoin" quoted Weird Cat and "watch BananaCoin"
watched it (confirmed live before the fix); negated acts ("don't
watch X") and "exit this call" also fired the opposite action.
Fix: bare references only ("watch it", "exit quote please") may use
the last checked token; a named-but-unresolvable or ambiguous token
clarifies and acts on nothing (unwatch removes nothing), negated
act verbs clarify or follow the positive instruction, and exiting
the call says goodbye. Remaining 5 wrong are coverage misses
(dump / keep tabs / follow / clear / delete), not guesses.

Pass 8 (2026-12-28, `pass8-synonyms`): those 5 synonym families now
work — "dump it" quotes an exit, "keep tabs on it" / "follow it"
watch, "delete it" / "unfollow" unwatch, "clear my watchlist"
empties the list — measured 8/25 → 25/25 on a synonym-plus-guard
intent set. Guards keep questions from becoming actions: "dump
risk" and "who can dump X" stay checks, "follow up on X" rechecks,
"don't dump X" clarifies, and a named-but-unknown synonym target
("dump BananaCoin") clarifies "will not guess" and acts on nothing.
59/59 tests.

Pass 9 (2026-12-29, `pass9-coingecko-fallback`): data-key expiry
prevention. Simulated expired Analyst key previously produced a
fake live "Fail. unknown scores 20" (endpoint errors swallowed,
chain RPC still answering). Now Pro -> free Demo -> labelled
fixture chain: simulated expired Pro (and expired Pro + bad Demo)
answers Weird Cat Fail 21 from captured demo data, spoken as not
live; a non-demo token with dead keys gets an honest could-not-
check. 59/59 tests.

Pass 10 (2026-12-30, `pass10-pack-truth`): submission-pack truth
sync, docs only, no behaviour change. README / SUBMISSION /
DEMO_SCRIPT audited line-by-line against the live pass 9 build and
`/health`; stale claims fixed (obsolete pre-promo wiring checklist,
`verdict_mode: live` in the demo pre-flight, $3-reserve-for-judging
wording that contradicted the promo-expiry warning, signature
"stub", unlabelled live exit-quote figure in the Devpost draft,
stale field character counts, missing pass 8/9 accomplishments).
DEMO_SCRIPT gained a fallback-labelling beat: what the caller hears
when data is captured demo data, never presented as live. 59/59
tests unchanged.

Pass 11 (2026-12-31, `pass11-act-labelling`): act-layer data-source
labelling. The verdict labelled captured demo data, but the exit
quote still claimed "current liquidity" and watch said "right now"
on captured numbers — the exact February fallback path. Now both
say "captured demo data, not live numbers" on fixture/fallback,
keep current wording only on live data, and use neutral wording
for unknown mode. 62/62 tests (3 new).

Pass 12 (2026-12-31, `pass12-judge-door`): judge first-30-seconds
pass. Landing page rebuilt: one-tap demo-token chips, verdict badge,
elapsed-time progress on slow live checks, double-submit guard,
chat auto-scroll, voice card with status dot, how-it-works/honesty
section, internal dev copy removed. Server: HEAD probes answered
(was 501), favicon 204, page cache/security headers. Stale
"Demo tier not configured" copy corrected in README/SUBMISSION
(Demo key live since the Dec 31 redeploy).

Pass 13 (2027-01-01, `pass13-tier-cooldown`): dead-tier latency.
Analyst key expired Dec 31, so every uncached check paid a doomed
Pro attempt before falling to Demo (live Solana check: 13.1 s).
A tier that just failed or returned degraded data is now skipped
for 15 minutes (`HOTLINE_TIER_COOLDOWN_SECONDS`); success clears
the cooldown, and a cooled tier is still tried when it is the
only live path for a non-demo token. Simulated expired Pro:
Pro attempted 3/3 token checks before, 1/3 after. 67/67 tests
(3 new).

Pass 14 (2027-01-01, `pass14-adaption-review`): Adaption Labs
GLM-5.2 fresh-eyes review plus DeepSeek adversarial cases, every
finding verified locally before fixing. Chat sessions no longer
share one proxy-IP rate bucket or drain the phone daily cap
(separate `HOTLINE_CHAT_DAILY_CAP`); non-dict JSON to /chat is a
clean 400 instead of a dropped connection; chat sessions are
pruned and per-session turns serialized; "clear watchlist except
Ant" / "unwatch all, not Ant" clarify instead of removing the
excepted token; "unwatch all" clears the list; mixed "yeah nah"
confirmation re-asks; stale did-you-mean candidates expire on a
new request; watchlist identity is by mint address, not display
name; LLM rephrase must keep the not-financial-advice line and
every number; websocket fragmented frames reassemble on FIN;
"ants" mishearing resolves. 77/77 tests (10 new).

Pass 15 (2027-01-02, `pass15-multi-intent`): compound asks.
Before, one intent won and the rest of the sentence was silently
dropped ("check Weird Cat and watch it" only watched, no verdict
spoken; "exit quote for Weird Cat and watch it" never watched).
Now up to three "and"/"then" clauses that each parse cleanly run
in spoken order on the same session state (a bare "watch it"
after a check acts on the token just checked; a bare name after
an act verb inherits it, so "watch Solana and Weird Cat" watches
both). A clause that does not parse cleanly (negation,
except-scope) falls back to whole-utterance guards, so nothing
acts on a negated or excepted token. 85/85 tests (8 new).

Pass 5 (2026-12-25, `pass5-submission-draft`): Devpost entry drafted
field-by-field in `SUBMISSION.md` against the live official rules —
10/11 fields paste-ready (architecture diagram optional), elevator
pitch measured 187/200 chars, phone/video as hand-fill placeholders.
Rules check corrected two assumptions: official deadline is 26 Jan
2027 06:30 IST (01:00 IST stays as the internal buffer target), and
**promo credit expires at the deadline (25 Jan 5 pm Pacific), before
judging (4–16 Feb)** — the $3 reserve may not fund judging-week
calls; confirm applied-credit behaviour in the Twilio console, chat
door is the $0 judging fallback. Also from the rules: pre-existing
projects must explain significant modification during the period
(the CoinGecko scoring agent predates it; all voice work is new) —
stated in the draft.

## Cost model

Planning figure: **$0.0785/min all-in** (voice + Conversation Relay
STT/TTS, to re-verify against the account's actual pricing at wiring
time). A 2-minute call ≈ $0.16. Keep a **$3** promo reserve untouched (≈38 minutes
of talk time) for the demo video and any pre-deadline calls — promo
credit expires 25 Jan 2027 5 pm Pacific, before February judging, so
it may not fund judging-week calls at all (chat door is the $0
fallback); size
`HOTLINE_DAILY_CALL_CAP` so worst-case abuse cannot eat the reserve:
e.g. cap 50 calls/day × 5 min max × $0.0785 ≈ $19.63 worst case —
tighten turns/duration first if credit is smaller. Text chat and
fixture mode cost $0. LLM chain is optional and free-tier; the hotline
must never depend on it.

## Fraud hardening (already in code)

Per-number (6/hr) and per-IP (30/hr) rate limits, daily hard cap,
12-turn / 5-minute / 45s-idle call caps, 500-char input cap, blocked
premium-rate prefixes, `X-Twilio-Signature` validation on `/twiml`
(active in production),
hashed-caller JSON logging with secret/PII fields stripped, frame-size
cap on the WebSocket. Before public launch also: put the server behind
HTTPS/WSS only, set a real `HOTLINE_LOG_HASH_SALT`, and alert on
`call_daily_cap` log events.

## Submission checklist

- [x] Repo public with MIT `LICENSE`
- [x] README with architecture + how to run (this file)
- [ ] Demo video **< 3 minutes**, live phone/browser call in the
      **first 15 seconds**, verdict + exit quote audible, numbers
      shown, fallback-labelling beat included (`DEMO_SCRIPT.md`)
- [x] Working phone number (in submission, not repo) **and** browser
      door (chat + Voice SDK call live)
- [x] Devpost entry drafted field-by-field (`SUBMISSION.md`,
      2026-12-25): act-layer framing, deterministic-engine
      differentiator, Twilio products used; phone number and video
      URL are hand-fill placeholders, never in this repo
- [x] Eligibility/rules re-checked live 2026-12-25
      (twilio.devpost.com/rules): India not excluded, Track 1,
      video public YouTube <3 min, judging 4–16 Feb 2027.
      Re-check once more on submission day
- [x] No secrets in repo; keys only in host env vars (secret-scanned
      before every push)

## Blockers / untested paths

- **Barge-in fix live, real-voice confirmation pending:** pass 2 fixed
  the interrupt handling (invalid interruptible value, blocked loop,
  stale-speech cancel; tests green, and every build since pass 4,
  including current `pass13-tier-cooldown`, carries it). One short real browser/phone call still needs to confirm it
  end to end; synthetic-voice loop (`voice-tests/`) proves
  TTS→ASR→agent, and token names are the weak link — the agent
  clarifies, never guesses.
- LLM providers unconfigured in production (`llm_providers: []` on
  `/health`) by design: the rule parser + deterministic engine carry
  the hotline with zero LLM keys.
- CoinGecko Analyst key expires 2026-12-31; the fallback chain above
  (pass9, simulated-expired-key proven) carries judging even if no
  key renews: free Demo key if configured, else labelled fixture
  demo tokens — never presented as live.
- Promo credit expires 25 Jan 2027 5 pm Pacific (rules, verified
  2026-12-25), before judging 4–16 Feb: confirm in the Twilio
  console whether applied credit survives that date; if not, phone
  and browser-voice doors need another funding decision before
  judging, and the chat door is the $0 fallback. No card/spend
  without the owner's explicit yes.
- WebSocket fragmentation: Relay sends whole JSON messages; the frame
  loop treats each text frame as one message (FIN-bit reassembly is
  simplified). Revisit if a live call shows fragmented frames.
- Spoken token names come from CoinGecko metadata; odd names may read
  awkwardly in TTS. Alias-map demo tokens are the safe demo path.
