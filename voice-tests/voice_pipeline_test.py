#!/usr/bin/env python3
"""Plan-2 voice test: TTS phrase -> Sign-Speak asr.1 transcription ->
live hotline /chat (same intent/verdict path as Relay prompts).
Headless real call is blocked by VM egress proxy (Chromium tunnel
fails); this proves voice->text->agent, not Twilio STT/barge-in."""
import base64, json, subprocess, time, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
HELPER = str(Path.home() / "workspace/custom-connectors/custom.sign-speak-v1/bin/sign_speak_v1.py")
PHRASES = {"check-weird-cat": "Check Weird Cat.", "check-solana": "Check Solana.",
           "help": "Help.", "goodbye": "Goodbye."}

def helper(*args):
    out = subprocess.run(["python3", HELPER, *args], capture_output=True, text=True)
    return json.loads(out.stdout)

def transcribe(mp3: Path) -> dict:
    body = json.dumps({"model": "asr.1", "input": {
        "data": base64.b64encode(mp3.read_bytes()).decode(),
        "mime_type": "audio/mpeg"}})
    job = helper("raw", "POST", "/audio/transcriptions", "--json", body)["body"]
    for _ in range(30):
        time.sleep(2)
        job = helper("raw", "GET", f"/audio/transcriptions/{job['id']}")["body"]
        if job["status"] in ("completed", "failed", "canceled"):
            return job
    return job

def chat(message: str) -> dict:
    req = urllib.request.Request(
        "https://token-risk-hotline-production.up.railway.app/chat",
        data=json.dumps({"message": message}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())

results = []
for name, spoken in PHRASES.items():
    job = transcribe(HERE / f"{name}.mp3")
    heard = (job.get("text") or "").strip()
    reply = chat(heard) if heard else {}
    row = {"phrase_file": f"{name}.mp3", "spoken": spoken, "asr_heard": heard,
           "asr_confidence": job.get("confidence"), "asr_status": job.get("status"),
           "agent_reply": reply.get("reply"), "latency_ms": reply.get("latency_ms")}
    results.append(row)
    print(json.dumps(row, indent=1), flush=True)

(HERE / "transcripts.json").write_text(json.dumps(results, indent=1) + "\n")
ok = sum(1 for r in results if r["asr_heard"] and r["agent_reply"])
print(f"voice->text->agent: {ok}/{len(results)}")
