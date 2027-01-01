# Demo script — Token Risk Hotline (< 3 minutes)

Goal: a judge hears a real call in the first 15 seconds, then the act
beat — verdict → exit quote → watch → verdict-flip alert — with the
numbers on screen. Two doors, same agent: phone (number is in the
Devpost submission, never in this repo) or the browser door at
https://token-risk-hotline-production.up.railway.app/ (voice call
button, or the text chat as the zero-risk fallback).

Numbers move with live data. Read what the agent actually says; never
caption a number you expected. Reference points from 2026-12-23 live:
Weird Cat FAIL 34, $500 exit impact 27.3%; Wrapped SOL exit impact
under 0.1%. Fixture mode (no key): Weird Cat FAIL 21, exit 30.5%.
Data chain is Pro key -> free Demo key -> labelled captured fixture
(demo tokens only). If a live tier is unavailable the agent says so
before the verdict, word for word: "Live data is unavailable right
now, so this uses captured demo data, not live numbers." A non-demo
token with dead keys gets an honest could-not-check, never a guess.

## Timed run (target 2:30)

**0:00–0:15 — live call first, no intro slide.**
Screen: phone dialling / browser page, tap **Call the hotline**.
Say nothing over the greeting. Caption: "Token Risk Hotline — call
before you ape."

**0:15–0:45 — verdict.**
You say: **"Check Weird Cat."**
Agent: filler ("Checking Weird Cat now…"), then FAIL verdict with
score, liquidity, holder risk, "not financial advice".
Caption the score + liquidity as spoken. One line of narration after:
"Deterministic engine. The LLM never invents a number."

**0:45–1:10 — act beat 1: exit quote.**
You say: **"Exit quote."** (or "What if I sell?")
Agent: selling about $500 would move the price ~27% against you
(live figure as spoken), verdict restated, "an estimate, not a trade".
Narration: "Advice is cheap. This prices your exit before you enter."

**1:10–1:35 — contrast + watch.**
You say: **"Exit quote for Solana."** → under a tenth of a percent.
You say: **"Watch Weird Cat."** → "Watching Weird Cat… I will flag it
first if the verdict has changed."
You say: **"What am I watching?"** → the per-call watchlist read back.

**1:35–2:00 — flip alert, honestly.**
You say: **"Check Weird Cat."** again. If the verdict flipped since
the watch, the agent leads with "Alert. Weird Cat changed from … to …"
before the fresh verdict. If it did not flip (the usual case live),
say so on camera — "no flip, no alert; the flip path is covered by
tests" — and show `test_watch_alert_on_verdict_flip` passing for
3 seconds. Never fake a flip.

**2:00–2:15 — fallback-labelling beat (honesty, 15 seconds).**
Do not fake a data outage. Two honest ways this lands, decided by
what `/health` shows on filming day:
- If the verdict earlier opened with "Live data is unavailable right
  now, so this uses captured demo data, not live numbers" — keep it
  in, caption that line, narration: "When live data lapses, it says
  so out loud. Captured demo data, never dressed up as live."
- If data was live throughout — show `/health` for 3 seconds
  (`verdict_mode` naming the chain, e.g.
  `live-pro+fixture-fallback`) with the same narration over it:
  "Pro key, free Demo key, then labelled captured data. It never
  presents stale numbers as live, and a token it cannot check gets
  an honest could-not-check."
Either way the beat is the label itself; never caption a fixture
number as a live one.

**2:15–2:30 — close.**
You say: **"Goodbye."**
End card, 3 lines max: phone + browser doors · deterministic verdict
+ exit quote + watch · Twilio Voice, Conversation Relay, Voice JS SDK.
Caption: "Risk screen, not financial advice."

## Fallbacks (decide before filming, not during)

- **Agent asks "Did you mean…?"** — say "yes". It clarifies, never
  guesses; that is a feature, keep it in if it happens once.
- **Token name misheard twice** — switch to the chat box on the same
  page and type the same lines; same agent, same numbers.
- **Live data looks odd / verdict differs from rehearsal** — keep
  filming, caption the spoken numbers. Only re-shoot if the agent
  errors or goes silent >10 s.
- **Agent opens with the captured-demo-data label** — that is the
  fallback working; keep filming, caption the label line (see the
  2:00 beat), and caption the numbers as captured, not live.
- **Phone door fails** — browser voice call; if that fails, chat door
  with the identical script. State which door was used in the
  submission text.
- **Barge-in beat (optional, only if it works first take):** interrupt
  the verdict mid-sentence with "exit quote" — playback stops and the
  new answer starts. If it stumbles, cut it; do not re-shoot for this.

## Pre-flight (5 minutes, $0)

1. `GET /health` — build marker current (`pass13-tier-cooldown` at the
   2027-01-01 sync), `verdict_mode` naming the configured chain
   (`live-pro+fixture-fallback` that day; `live-pro+live-demo+
   fixture-fallback` once the free Demo key is configured — never a
   bare `live`), `browser_call: true`. Which mode you see decides
   which variant of the 2:00 fallback beat you film.
2. One chat-door pass of the exact lines above; note today's numbers.
3. Daily call cap and $3 judging reserve untouched; demo calls are
   the only planned promo spend.
4. Record screen + call audio; check the verdict and exit-quote
   numbers are audible before calling it done.
