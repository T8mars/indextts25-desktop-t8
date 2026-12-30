"""Exercise the four Desktop reference inputs in a fresh Chromium context.

Run with Playwright and its Chromium installed, against a local Desktop WebUI.
The fake device generates test audio without accessing a physical microphone.
"""
from __future__ import annotations

import argparse
import io
import wave

from playwright.sync_api import sync_playwright


# Only the test browser counts resources. Never install probes in the app.
PROBE = """(() => {
  const tracks = [], contexts = [], frames = new Set();
  const capture = MediaDevices.prototype.getUserMedia;
  MediaDevices.prototype.getUserMedia = async function (...args) {
    const stream = await capture.apply(this, args);
    tracks.push(...stream.getTracks());
    return stream;
  };
  window.AudioContext = class extends window.AudioContext {
    constructor(...args) { super(...args); contexts.push(this); }
  };
  const request = window.requestAnimationFrame.bind(window);
  const cancel = window.cancelAnimationFrame.bind(window);
  window.requestAnimationFrame = callback => {
    const id = request(t => { frames.delete(id); callback(t); });
    frames.add(id);
    return id;
  };
  window.cancelAnimationFrame = id => { frames.delete(id); cancel(id); };
  window.resourceCounts = () => ({
    live: tracks.filter(t => t.readyState === "live").length,
    opened: tracks.length,
    contexts: contexts.filter(c => c.state !== "closed").length,
    frames: frames.size
  });
})();"""


def exercise(page, name, cycles):
    target = "t8-reference-" + name
    audio = page.locator("#" + target)
    panel = page.locator(f'.t8-recorder[data-target="{target}"]')

    def button(action):
        return panel.locator(f'[data-action="{action}"]')

    def wait_for_audio(playing=False):
        # WaveSurfer puts the player inside an open shadow root.
        players = audio.locator("audio")
        for _ in range(100):
            if players.evaluate_all(
                """(els, playing) => els.some(a => playing
                    ? !a.paused && a.currentTime > 0.1
                    : a.readyState >= 2 && a.duration > 0.5)""",
                playing,
            ):
                return
            page.wait_for_timeout(100)
        raise AssertionError(f"Audio did not become ready: {panel.inner_text()}")

    def clear():
        audio.locator('[aria-label="Clear"]').first.click()
        audio.locator('input[type="file"]').wait_for(state="attached")
        # Allow the previous Gradio clear event and player teardown to finish.
        page.wait_for_timeout(450)

    button("start").wait_for()
    before = page.evaluate("resourceCounts()")
    for i in range(cycles):
        button("start").click()
        button("stop").wait_for()
        page.wait_for_timeout(2100)
        if i == 1:
            button("pause").click()
            button("pause").click()
        button("stop").click()
        wait_for_audio()
        page.wait_for_timeout(5000)
        counts = page.evaluate("resourceCounts()")
        print(name, i + 1, counts, flush=True)
        assert counts["live"] == counts["contexts"] == 0
        assert counts["opened"] == before["opened"] + i + 1
        assert counts["frames"] <= before["frames"] + 1
        audio.locator('[aria-label="Play"]').first.click()
        wait_for_audio(playing=True)
        audio.locator('[aria-label="Pause"]').first.click()
        clear()

    wav = io.BytesIO()
    with wave.open(wav, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", ""))
        stream.writeframes(bytes([0, 1, 0, 255]) * 12000)
    # Re-upload the same bytes under the same filename. On Windows Gradio
    # defers replacement of an existing cache entry to a background task.
    for _ in range(2):
        audio.locator('input[type="file"]').set_input_files(
            {"name": "test.wav", "mimeType": "audio/wav", "buffer": wav.getvalue()}
        )
        wait_for_audio()
        page.wait_for_timeout(500)
        clear()
    print(name, "Repeated WAV upload OK", flush=True)


def check_cleanup(page):
    panel = page.locator('.t8-recorder[data-target="t8-reference-prompt"]')
    start = panel.locator('[data-action="start"]')
    cancel = panel.locator('[data-action="cancel"]')
    stop = panel.locator('[data-action="stop"]')
    page.evaluate("async () => { window.other = await navigator.mediaDevices.getUserMedia({audio:true}); }")
    for event in ("cancel", "tab", "pagehide"):
        start.click()
        stop.wait_for()
        if event == "tab":
            page.get_by_role("tab", name="角色音色库").click()
            page.wait_for_timeout(600)
            page.get_by_role("tab", name="语音生成").click()
        elif event == "pagehide":
            page.evaluate('window.dispatchEvent(new Event("pagehide"))')
        else:
            cancel.click()
        start.wait_for()
        assert page.evaluate("resourceCounts().live") == 1
        assert page.evaluate("other.getTracks()[0].readyState") == "live"
    page.evaluate("other.getTracks()[0].stop()")
    page.evaluate("""() => {
        const get = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
        navigator.mediaDevices.getUserMedia = async (...args) => {
            await new Promise(resolve => setTimeout(resolve, 700));
            return get(...args);
        };
    }""")
    start.click()
    cancel.click()
    page.wait_for_timeout(1400)
    assert page.evaluate("resourceCounts().live") == 0
    page.evaluate("""() => {
        navigator.mediaDevices.getUserMedia = async () => { throw new Error("permission denied"); };
    }""")
    start.click()
    panel.get_by_text("无法录音", exact=False).wait_for()
    assert page.evaluate("resourceCounts().live") == 0
    print("Cancel, tab change, pagehide, separate stream and permission checks OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=7860)
    parser.add_argument("--chromium")
    parser.add_argument("--cycles", type=int, default=8)
    args = parser.parse_args()
    with sync_playwright() as driver:
        browser = driver.chromium.launch(
            executable_path=args.chromium,
            args=["--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream"],
        )
        print("Chromium", browser.version)
        page = browser.new_page(locale="en-US", viewport={"width": 1500, "height": 1050})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script(PROBE)
        page.goto(f"http://127.0.0.1:{args.port}/", wait_until="domcontentloaded")
        exercise(page, "prompt", args.cycles)
        page.get_by_role("tab", name="角色音色库").click()
        exercise(page, "voice", args.cycles)
        page.get_by_text("情感参考音频", exact=True).filter(visible=True).first.click()
        exercise(page, "emotion", args.cycles)
        page.get_by_role("tab", name="实验 audio.cpp 后端").click()
        exercise(page, "cpp", args.cycles)
        page.get_by_role("tab", name="语音生成").click()
        check_cleanup(page)
        assert not errors, errors
        browser.close()


if __name__ == "__main__":
    main()
