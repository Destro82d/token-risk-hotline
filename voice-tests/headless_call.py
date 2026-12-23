#!/usr/bin/env python3
"""Automated real-voice test: headless Chromium fake-mic WAV -> Twilio
browser call -> ConversationRelay agent. Records remote audio + status
timeline. Spends ~1 min Twilio promo per run; keep runs rare."""
import asyncio, json, os, sys, time
from pathlib import Path
from playwright.async_api import async_playwright

HERE = Path(__file__).resolve().parent
URL = "https://token-risk-hotline-production.up.railway.app/"
WAV = HERE / "call-timeline.wav"
EXE = Path.home() / ".cache/ms-playwright/chromium_headless_shell-1255/chrome-headless-shell-linux64/chrome-headless-shell"
CALL_SECONDS = 40

HOOK = """
window.__remoteChunks = []; window.__recorder = null;
const OrigPC = window.RTCPeerConnection;
window.RTCPeerConnection = function(...args) {
  const pc = new OrigPC(...args);
  pc.addEventListener('track', (e) => {
    try {
      const ctx = new AudioContext();
      const src = ctx.createMediaStreamSource(e.streams[0]);
      const dest = ctx.createMediaStreamDestination();
      src.connect(dest);
      const rec = new MediaRecorder(dest.stream);
      rec.ondataavailable = (ev) => { if (ev.data.size) window.__remoteChunks.push(ev.data); };
      rec.start(1000); window.__recorder = rec;
      window.__trackAt = Date.now();
    } catch (err) { window.__recErr = String(err); }
  });
  return pc;
};
window.RTCPeerConnection.prototype = OrigPC.prototype;
"""

async def main():
    log = []
    t0 = time.time()
    def note(msg):
        line = f"[{time.time()-t0:6.2f}s] {msg}"
        print(line, flush=True); log.append(line)
    async with async_playwright() as p:
        from urllib.parse import urlparse, unquote
        raw = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or ""
        u = urlparse(raw)
        proxy = None
        if u.hostname:
            proxy = {"server": f"{u.scheme}://{u.hostname}:{u.port}"}
            if u.username:
                proxy["username"] = unquote(u.username)
                proxy["password"] = unquote(u.password or "")
        browser = await p.chromium.launch(
            executable_path=str(EXE),
            proxy=proxy,
            args=["--use-fake-device-for-media-stream",
                  "--use-fake-ui-for-media-stream",
                  f"--use-file-for-fake-audio-capture={WAV}",
                  "--autoplay-policy=no-user-gesture-required",
                  "--mute-audio"])
        ctx = await browser.new_context(permissions=["microphone"])
        page = await ctx.new_page()
        await page.add_init_script(HOOK)
        page.on("console", lambda m: note(f"console.{m.type}: {m.text[:200]}"))
        page.on("pageerror", lambda e: note(f"pageerror: {str(e)[:200]}"))
        await page.goto(URL, wait_until="networkidle", timeout=60000)
        note("page loaded")
        await page.wait_for_function(
            "document.getElementById('call-btn') && !document.getElementById('call-btn').disabled",
            timeout=30000)
        note("call button ready: " + await page.inner_text("#call-status"))
        await page.click("#call-btn")
        note("clicked Call (fake mic timeline starts)")
        last = ""
        deadline = time.time() + CALL_SECONDS
        while time.time() < deadline:
            status = await page.inner_text("#call-status")
            if status != last:
                note("status: " + status); last = status
                if "error" in status.lower() or "ended" in status.lower():
                    break
            await asyncio.sleep(0.5)
        # grab recording
        b64 = await page.evaluate("""async () => {
          if (window.__recorder && window.__recorder.state !== 'inactive') {
            await new Promise(r => { window.__recorder.onstop = r; window.__recorder.stop(); });
          }
          const blob = new Blob(window.__remoteChunks, {type: 'audio/webm'});
          const buf = await blob.arrayBuffer();
          let bin = ''; const bytes = new Uint8Array(buf);
          for (let i = 0; i < bytes.length; i += 32768)
            bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 32768));
          return {b64: btoa(bin), size: blob.size, trackAt: window.__trackAt || null,
                  recErr: window.__recErr || null};
        }""")
        note(f"remote recording bytes={b64['size']} trackAt={b64['trackAt']} recErr={b64['recErr']}")
        if b64["size"]:
            import base64
            (HERE / "agent-remote.webm").write_bytes(base64.b64decode(b64["b64"]))
        try:
            await page.click("#hangup-btn", timeout=3000)
            note("clicked Hang up")
            await asyncio.sleep(2)
            note("final status: " + await page.inner_text("#call-status"))
        except Exception as e:
            note(f"hangup click skipped: {e}")
        await page.screenshot(path=str(HERE / "call-page.png"))
        await browser.close()
    (HERE / "call-log.txt").write_text("\n".join(log) + "\n")

if __name__ == "__main__":
    asyncio.run(main())
