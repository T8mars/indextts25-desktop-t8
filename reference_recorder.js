// Installed once by Gradio Blocks. Only the reference controls own these streams.
(() => {
  if (window.__t8ReferenceRecorder) return;
  window.__t8ReferenceRecorder = true;
  let active = null;

  function waveFile(buffer) {
    // A mono PCM16 WAV works with both the Python and audio.cpp backends.
    const samples = buffer.getChannelData(0);
    const bytes = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(bytes);
    const tag = (at, text) => {
      for (let i = 0; i < text.length; ++i) view.setUint8(at + i, text.charCodeAt(i));
    };
    tag(0, "RIFF");
    view.setUint32(4, bytes.byteLength - 8, true);
    tag(8, "WAVEfmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, buffer.sampleRate, true);
    view.setUint32(28, buffer.sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    tag(36, "data");
    view.setUint32(40, samples.length * 2, true);
    for (let i = 0; i < samples.length; ++i) {
      const sample = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(44 + i * 2, sample * (sample < 0 ? 32768 : 32767), true);
    }
    return new File([bytes], "reference.wav", {type: "audio/wav"});
  }

  function render(panel, state, message) {
    const recording = state === "recording" || state === "paused";
    panel.querySelector("select").hidden = state !== "idle";
    for (const button of panel.querySelectorAll("button")) {
      const action = button.dataset.action;
      button.hidden = action === "start" ? state !== "idle"
        : action === "cancel" ? state === "idle" : !recording;
      if (action === "pause") button.textContent = state === "paused" ? "继续" : "暂停";
    }
    panel.querySelector("output").textContent = message;
  }

  function release(session) {
    clearInterval(session.timer);
    session.stream?.getTracks().forEach(track => track.stop());
    session.stream = null;
  }

  function discard(session, message = "已取消") {
    if (active !== session) return;
    active = null;
    const recorder = session.recorder;
    if (recorder && recorder.state !== "inactive") recorder.stop();
    release(session);
    render(session.panel, "idle", message);
  }

  async function finish(session) {
    if (session !== active) return;
    release(session);
    const {panel, input, chunks} = session;
    render(panel, "encoding", "正在处理录音…");
    try {
      const data = await new Blob(chunks).arrayBuffer();
      const context = new AudioContext();
      let decoded;
      try {
        decoded = await context.decodeAudioData(data);
      } finally {
        await context.close();
      }
      if (session !== active) return;
      if (!input.isConnected || !panel.getClientRects().length) {
        discard(session, "输入已切换，录音已取消");
        return;
      }
      const transfer = new DataTransfer();
      transfer.items.add(waveFile(decoded));
      input.files = transfer.files;
      input.dispatchEvent(new Event("change", {bubbles: true}));
      discard(session, "");
    } catch (error) {
      discard(session, "录音处理失败，请重新录音或上传 WAV。");
    }
  }

  async function start(panel) {
    if (active) {
      render(panel, "idle", "请先停止另一处录音");
      return;
    }
    const input = document.getElementById(panel.dataset.target)?.querySelector('input[type="file"]');
    if (!input) {
      render(panel, "idle", "请先清空已有音频再录音");
      return;
    }
    const deviceId = panel.querySelector("select").value;
    const session = active = {panel, input, chunks: [], elapsed: 0};
    render(panel, "starting", "正在请求麦克风权限…");
    // Stop on tab switches, hidden emotion controls and component replacement,
    // including while the browser permission prompt is still open.
    session.timer = setInterval(() => {
      if (!panel.getClientRects().length || !input.isConnected) {
        discard(session, "输入已切换，录音已取消");
      } else if (session.recorder?.state === "recording") {
        const seconds = Math.floor((session.elapsed + performance.now() - session.started) / 1000);
        panel.querySelector("output").textContent = "录音中 " + seconds + " 秒";
      }
    }, 250);
    try {
      session.stream = await navigator.mediaDevices.getUserMedia({
        audio: deviceId ? {deviceId: {exact: deviceId}, channelCount: 1} : {channelCount: 1}
      });
      if (session !== active) {
        release(session);
        return;
      }
      const recorder = session.recorder = new MediaRecorder(session.stream);
      recorder.ondataavailable = event => {
        if (session === active && event.data.size) session.chunks.push(event.data);
      };
      recorder.onerror = () => discard(session, "录音中断，请检查设备");
      recorder.onstop = () => finish(session);
      recorder.start();
      session.started = performance.now();
      render(panel, "recording", "录音中 0 秒");
    } catch (error) {
      discard(session, "无法录音，请检查麦克风权限与设备，或上传 WAV。");
    }
  }

  document.addEventListener("click", event => {
    const button = event.target.closest?.(".t8-recorder button[data-action]");
    if (!button) return;
    const panel = button.closest(".t8-recorder");
    const action = button.dataset.action;
    if (action === "start") return start(panel);
    if (active?.panel !== panel) return;
    if (action === "cancel") return discard(active);
    const recorder = active.recorder;
    if (!recorder || recorder.state === "inactive") return;
    if (action === "stop") {
      recorder.stop();
      release(active);
      render(panel, "encoding", "正在处理录音…");
    } else if (recorder.state === "paused") {
      recorder.resume();
      active.started = performance.now();
      render(panel, "recording", "录音中");
    } else {
      recorder.pause();
      active.elapsed += performance.now() - active.started;
      render(panel, "paused", "已暂停");
    }
  });

  document.addEventListener("focusin", async event => {
    const select = event.target.closest?.(".t8-recorder select");
    if (!select || !navigator.mediaDevices) return;
    try {
      const devices = await navigator.mediaDevices.enumerateDevices();
      const selected = select.value;
      select.options.length = 1;
      for (const device of devices) {
        if (device.kind === "audioinput" && device.deviceId && device.deviceId !== "default") {
          select.add(new Option(device.label || "麦克风 " + select.length, device.deviceId));
        }
      }
      select.value = selected;
      if (select.selectedIndex === -1) select.selectedIndex = 0;
    } catch {
      // The browser may only expose the default input before permission is granted.
    }
  });
  window.addEventListener("pagehide", () => { if (active) discard(active); });
})();
