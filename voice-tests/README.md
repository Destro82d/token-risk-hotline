# Automated voice tests (2026-12-23)

User idea: create our own voice, record it, test the hotline end to end.

## Option 1 — headless Chromium fake-mic real call: BLOCKED on this VM
- Chromium headless shell + Playwright available; fake-mic WAV timeline
  built (`call-timeline.wav`, 42.7s: silence → "Check Weird Cat" →
  silence → "Check Solana" → silence → "Goodbye").
- `headless_call.py` launches with `--use-fake-device-for-media-stream
  --use-file-for-fake-audio-capture=call-timeline.wav`, clicks Call,
  records remote WebRTC audio + status timeline.
- Blocker: VM egress goes through an authenticated proxy; Chromium
  gets `ERR_TUNNEL_CONNECTION_FAILED` for the Railway page even with
  proxy credentials split correctly. curl works, Chromium doesn't.
  WebRTC media (UDP) would likely fail too. No Twilio minutes spent.
- Re-run anywhere with direct internet:
  `pip install playwright && python3 headless_call.py`
  (spends ~1 min promo per run).

## Option 2 — TTS voice → ASR → live agent: WORKED
Sign-Speak tts.1 generated the caller voice (tiny credit, ~0.002/line),
asr.1 transcribed it back, transcript fed to live `/chat`
(same intent/verdict path as Relay prompts). `voice_pipeline_test.py`,
results in `transcripts.json`:

| Spoken | ASR heard | Agent |
|---|---|---|
| Check Weird Cat. | Check weird cat | FAIL verdict, correct |
| Check Solana. | Check | clarification, no guess |
| Help. | Help | help script |
| Goodbye. | Goodbye. | goodbye script |
| Please check Solana now. | Please check eleven now. | clarification, no guess |
| Weird Cat slow/low + fast/high pitch variants | (empty) | — |

## Proof level — honest
- Proven: synthetic voice → speech recognition → agent intent/verdict
  loop; token-name recognition is the weak link ("Solana" → dropped /
  "eleven" in asr.1), agent never guesses on mishearing.
- NOT proven: Twilio's own STT, real-call audio, barge-in. That still
  needs one real browser/phone call, or running `headless_call.py`
  from a machine with direct internet.
- Note: asr.1 ≠ Twilio ConversationRelay STT; Twilio has recognition
  hints for demo token names, asr.1 test had none.

## Act-intent variants (2026-12-24, pass4-voice-act)
37 judge-style phrasings for exit quote / watch / watchlist / unwatch
(+ mishearings) driven through a real local session, before → after
the intent-pattern fix: **23 pass / 2 clarify / 12 wrong-or-missed →
36 / 1 / 0**. Synthetic TTS (tts.1) → ASR (asr.1) → agent for six
canonical act lines ("Exit quote.", "What if I sell Weird Cat?",
"Watch it.", "Keep an eye on it.", "What am I watching?",
"Stop watching Weird Cat."): **6/6** heard correctly, correct intent,
correct reply (`transcripts-act.json`; audio kept out of the repo).
Still not proven: Twilio's own STT / real-call audio / barge-in —
one short real call remains the open check.
