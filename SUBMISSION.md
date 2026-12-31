# Devpost submission draft — Token Risk Hotline

Draft prepared 2026-12-25 against the official rules at
https://twilio.devpost.com/rules (read live that day); truth-synced
2026-12-31 against the live build (`pass11-act-labelling`, `/health`
`verdict_mode: live-pro+fixture-fallback` that day — free Demo tier
not yet configured in the host env, labelled fixture fallback armed). Paste each
fenced block into the matching Devpost field. Two values are
deliberately NOT in this public repo and must be filled in by hand at
submission time: the phone number and the YouTube video URL.

## Rules snapshot (verified 2026-12-25)

- **Deadline:** 25 Jan 2027, 5:00 pm Pacific = **26 Jan 2027, 06:30
  IST**. Internal submit target stays **26 Jan 01:00 IST** (5.5 h
  buffer). Drafts can be saved on Devpost before the deadline; no
  changes after it.
- **Eligibility:** individuals of majority age where they reside;
  excluded places are Brazil, Quebec, Russia, Crimea, Cuba, Iran,
  North Korea and comprehensively US-sanctioned countries. **India
  is not excluded.**
- **Track:** Track 1, The Voice AI Agent (automated phone hotline).
- **Required:** working agent on Conversation Relay / Agent Connect /
  Media Streams / Elastic SIP; text description; public repo
  (GitHub/GitLab/Bitbucket) with open-source licence visible at the
  top of the repo page; public YouTube demo video **under 3 minutes**
  showing the project functioning; the phone number used (or an
  outbound-call trigger). Architecture diagram optional.
- **Judging:** 4–16 Feb 2027; winners 19 Feb 2027, 2 pm Pacific.
  Five equally weighted criteria: Technological Implementation
  (real-time speech, interruptions, latency, AI model integration),
  Design (natural call, turn-taking, error handling), Potential
  Impact, Innovation/Idea, Presentation (live call end to end in the
  video). Project must stay available free to judges until judging
  ends.
- **Promo credit warning:** $25 promo codes **expire 25 Jan 2027,
  5 pm Pacific** — the submission deadline, before judging. Do not
  assume leftover promo balance funds judging-week calls; confirm in
  the Twilio console what happens to applied credit after that date,
  and keep the $0 chat door as the judging fallback either way.
- **New & existing:** a project that existed before 1 Dec 2026 must
  have been significantly modified during the submission period, and
  the submission should explain how (see "How we built it" below).

## Field 1 — Project name

```text
Token Risk Hotline
```

## Field 2 — Elevator pitch (Devpost limit: 200 characters)

```text
Call before you ape: name a Solana token, hear a deterministic PASS / CAUTION / FAIL verdict with auditable numbers, price your exit, and put it on watch — the LLM never invents a number.
```

## Field 3 — Track

```text
Track 1: The Voice AI Agent
```

## Field 4 — About the project (paste as one markdown block)

```markdown
## Inspiration
People buy Solana memecoins from a phone screen in seconds, with no
risk check at all. A dashboard is one more tab nobody opens at the
moment of temptation. A phone call is: dial, say the token name, hear
the verdict before you buy. And advice alone is cheap — an agent
should help you act, not just opine.

## What it does
Call the number (or use the browser voice/chat door), say "check
Weird Cat", and the agent answers with a deterministic PASS / CAUTION
/ FAIL verdict, a 0-100 score, and the numbers behind it: liquidity,
holder concentration, contract risks. Then it acts:
- "Exit quote" prices getting out: selling about $500 of a thin
  memecoin moves the price roughly 30% against you on captured demo
  data (27.3% measured live on 23 Dec), versus under 0.1% for
  Wrapped SOL. An estimate, not a trade.
- "Watch it" adds the token to a per-call watchlist; re-checking a
  watched token whose verdict flipped leads with an alert:
  "Alert. Weird Cat changed from Caution to Fail."
It clarifies instead of guessing: misheard or ambiguous token names
get a "Did you mean...?" confirmation, never a silent verdict on the
wrong token. Every verdict ends with "not financial advice".

## How we built it
Twilio Voice + Conversation Relay carry the live call (speech
recognition, text-to-speech, turn-taking, barge-in interrupts); the
Twilio Voice JS SDK powers the browser call door; a text chat door
reaches the identical agent as a zero-cost fallback. The server is
Python 3.12 standard library only — hand-rolled WebSocket framing,
HS256 JWT minting for browser-call tokens, HMAC signature validation
on the TwiML webhook.
The verdict engine is deterministic: live CoinGecko + Solana RPC data
scored by an auditable rubric. Data tiers chain automatically — Pro
key, then a free Demo key, then clearly labelled captured fixture
data for the demo tokens — so a lapsed data key can never dead-loop
judging or pass stale numbers off as live: the agent says out loud
that the data is captured demo data, not live numbers, and a token
with no fixture gets an honest "could not check" instead of a guess. An LLM chain (NVIDIA NIM / Groq /
Gemini failover) may extract intent or rephrase, but any rephrase
that changes the verdict word or a single number is discarded — and
the hotline runs fully with zero LLM keys, which is how production
runs today. The scoring agent existed before this hackathon (built
for a CoinGecko competition); everything voice — the hotline, act
layer, browser door, fraud guards, latency work — was built during
this submission period.
Fraud and cost guards are first-class: per-number and per-IP rate
limits, a hard daily call cap, turn/duration/idle caps, blocked
premium-rate prefixes, hashed caller ids in logs.

## Challenges we ran into
Latency: first live verdicts took 8-30 seconds. Parallel fetches,
per-endpoint timeouts, verdict caching with startup warm-up, and
spoken filler ("Checking Weird Cat now...") brought cached answers
to about half a second. Accent and mishearings: recognition hints, a
mishearing map ("wired cat", "salana"), high-confidence fuzzy
matching, and confirmation for medium confidence. Barge-in: interrupt
handling so a caller can cut in mid-verdict with "exit quote".

## Accomplishments that we're proud of
- 62 automated tests green, fixture mode, no keys or network needed.
- Act-intent voice hardening measured: 37 judge-style phrasings went
  from 23 pass / 12 wrong-or-missed to 36 pass / 0 wrong; a second
  49-phrasing audit (2026-12-27) went 24 pass / 16 wrong to
  35 pass / 5 wrong, fixing act requests that named an unknown
  token silently acting on the last checked token instead; the
  remaining 5 synonym families (dump / keep tabs / follow / delete /
  clear) were then closed 8/25 to 25/25 (2026-12-28).
- Data-key expiry cannot fake a verdict: with a simulated expired
  Pro key (and expired Pro + invalid Demo key) the demo tokens
  answer from labelled captured data, spoken as not live, and a
  non-demo token gets an honest could-not-check (2026-12-29).
- The agent cannot hallucinate a number: verdicts are computed, and
  LLM rephrases are verified digit-by-digit or thrown away.
- Three doors, one agent: phone, browser voice, text chat.

## What we learned
Voice agents earn trust by acting and by refusing to guess. Pricing
the exit changed the product from a score-reader into a decision
tool; clarifying a misheard token name matters more than answering
fast.

## What's next
Outbound watch alerts (SMS/WhatsApp) when a watched verdict flips,
and more chains. Honest limits today: watchlists live only for the
call, exit quotes are liquidity estimates not executable prices, and
if the live data keys lapse, demo tokens fall back to clearly
labelled captured fixture data (spoken as not live) while any other
token gets an honest could-not-check — never a fabricated score.
```

## Field 5 — Built with (tags)

```text
twilio-voice, twilio-conversation-relay, twilio-voice-js-sdk, python, coingecko-api, solana, railway, websockets
```

## Field 6 — Try it out (links)

```text
https://token-risk-hotline-production.up.railway.app/
https://github.com/Destro82d/token-risk-hotline
```

## Field 7 — Code repository URL

```text
https://github.com/Destro82d/token-risk-hotline
```

## Field 8 — Phone number (fill in by hand; never commit it)

```text
[PHONE NUMBER — paste from the Twilio console at submission time]
```

## Field 9 — Demo video URL (fill in after filming; public YouTube, under 3:00)

```text
[YOUTUBE URL — script in DEMO_SCRIPT.md, target 2:30, live call in first 15 seconds]
```

## Field 10 — Testing instructions for judges

```text
Fastest path (no phone needed): open
https://token-risk-hotline-production.up.railway.app/ and tap
"Call the hotline" for a browser voice call, or use the text chat on
the same page — same agent, same numbers. Phone path: dial the
number in this submission. Try, in order: "Check Weird Cat" (FAIL
verdict with numbers), "Exit quote" (what selling ~$500 would cost
in price impact), "Exit quote for Solana" (under 0.1% contrast),
"Watch Weird Cat", "What am I watching?", then "Goodbye". If the
agent asks "Did you mean...?", say "yes" — it clarifies rather than
guessing. If the agent opens with "Live data is unavailable right
now, so this uses captured demo data, not live numbers", that is the
labelled fallback working as designed — the verdict that follows is
real captured demo data, never passed off as live. Health check:
/health on the same host reports the live build and verdict mode.
No login anywhere. Daily call cap and rate
limits protect the promo balance; if the phone door is capped, the
chat door always works.
```

## Field 11 — Architecture diagram (optional)

Use the ASCII diagram in `README.md` rendered as an image, or skip:
the rules make it optional and the README carries it. Decide at
submission time; do not block on it.

## Measured field coverage (re-measured 2026-12-30)

10 of 11 fields drafted; the 11th (architecture diagram) is optional.
2 values are hand-fill placeholders by design (phone, video URL).
Character counts measured on the fenced blocks above: name 18,
elevator pitch **187 / 200 limit**, track 27, about 4,885, tags 112,
try-it links 101, repo URL 47, testing instructions 1,029. Only the
elevator pitch has a known hard Devpost limit; re-verify limits on
the live form at entry time.

## Pre-submit checklist (from the rules, not memory)

- [ ] Devpost draft saved early; final submit by 26 Jan 2027
      01:00 IST internal target (official 06:30 IST).
- [ ] Phone number pasted into the submission only — verified absent
      from this repo (grep, re-verified 2026-12-30).
- [ ] Video public on YouTube, under 3:00, live call audible in the
      first 15 seconds, no third-party music/trademarks.
- [ ] Repo public, MIT licence visible at top of repo page.
- [ ] Twilio balance checked: promo credit expires at the deadline;
      judging runs 4–16 Feb — confirm what funds judging-week calls,
      chat door is the $0 fallback.
- [x] Data-key expiry cannot dead-loop judging: Pro -> free Demo ->
      labelled fixture chain shipped pass9 (simulated expired key
      proven); fixture numbers never presented as live.
- [ ] `/health` shows current build (`pass11-act-labelling` at the
      2026-12-31 sync), `verdict_mode` naming the chain, and
      `browser_call: true` on submission day.
