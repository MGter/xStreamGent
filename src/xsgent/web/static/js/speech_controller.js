// Browser-side microphone lifecycle; only this module owns the recording
// socket, stream, worklet and audio context. No audio is sent through chat RPCs.
import {
  beginRecording, cancelOrSwitchSession, createSpeechState, getPreviewText,
  onDraftChanged, onSpeechClosed, onSpeechDisconnected, onSpeechFinal,
  onSpeechPartial, onSpeechReady, requestSpeechStop,
} from "./speech_state.js";
import { h, icon } from "./util.js";

const QUEUE_LIMIT = 512 * 1024;
const READY_TIMEOUT_MS = 25_000;
const FLUSH_TIMEOUT_MS = 2500;
const CLOSE_TIMEOUT_MS = 15_000;
const CLOSE_TIMEOUT_MS_BATCH = 45_000;
// Leave a few seconds for draining before the server's own 180s ceiling.
const CLIENT_RECORDING_LIMIT_MS = 175_000;
const MAX_TRANSCRIPT_CHARS = 128 * 1024;
let pageRecordingOwner = null;

function recordingId() {
  return "r-" + Array.from(crypto.getRandomValues(new Uint8Array(16)),
    (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function microphoneError(error) {
  switch (error?.name) {
    case "NotAllowedError":
    case "PermissionDeniedError":
    case "SecurityError":
      return "麦克风权限被拒绝，请检查浏览器或系统隐私设置。";
    case "NotFoundError":
    case "DevicesNotFoundError":
    case "OverconstrainedError":
      return "找不到可用的麦克风设备，请连接设备后重试。";
    case "NotReadableError":
    case "TrackStartError":
      return "麦克风暂不可用，可能已被其他程序占用。";
    default:
      return "无法开始麦克风采集，请检查浏览器音频支持或设备。";
  }
}

/** Small UI component, created once per ChatPane. Hooks never submit a chat
 * message: the only mutation allowed is explicit insertion into its draft. */
export class SpeechController {
  constructor({ api, getSession, getDraft, getCursor, canRecord, canAutoInsert, insert }) {
    this.getSession = getSession;
    this.getDraft = getDraft;
    this.getCursor = getCursor;
    this.canRecord = canRecord;
    this.canAutoInsert = canAutoInsert;
    this.insert = insert;
    this.api = api;
    this.state = createSpeechState();
    this.run = null;
    this.disposed = false;
    this.button = h("button.icon-button.speech-mic", {
      type: "button", onclick: () => this.toggle(), title: "开始语音听写",
      ariaLabel: "开始语音听写", ariaPressed: "false",
    }, icon("mic"));
    this.status = h("span.speech-status", { role: "status", ariaLive: "polite" });
    this.preview = h("div.speech-preview", { hidden: true, ariaLabel: "语音识别预览" });
    this.cancelButton = h("button.speech-action", {
      type: "button", onclick: () => this.cancel(), hidden: true,
    }, "取消听写");
    this.insertButton = h("button.speech-action", {
      type: "button", onclick: () => this.insertManual(), hidden: true,
    }, "插入已定稿文本");
    this.discardButton = h("button.speech-action", {
      type: "button", onclick: () => this.cancel(), hidden: true,
    }, "丢弃听写");
    this.row = h("div.speech-dictation", { hidden: true },
      h("div.speech-controls", {}, this.status, this.cancelButton,
        this.insertButton, this.discardButton),
      this.preview);
    this.onDisconnect = () => {
      if (this.run) this.#fail(this.run, "聊天连接已断开，听写已停止。");
    };
    this.onPageHide = () => this.cancel();
    this.api.addEventListener("close", this.onDisconnect);
    window.addEventListener("pagehide", this.onPageHide);
    this.#render();
  }

  #render() {
    if (this.disposed) return;
    const { phase, error, pendingManualText } = this.state;
    const active = phase === "connecting" || phase === "recording" || phase === "stopping";
    const recording = phase === "recording";
    const label = phase === "connecting" ? "取消语音连接"
      : recording ? "停止语音听写"
        : phase === "stopping" ? "正在结束语音听写" : "开始语音听写";
    this.button.title = this.button.ariaLabel = label;
    this.button.ariaPressed = String(active);
    this.button.disabled = phase === "stopping";
    this.button.classList.toggle("active", active);
    this.button.classList.toggle("recording", recording);
    this.button.replaceChildren(icon(recording || phase === "stopping" ? "stop" : "mic"));
    this.cancelButton.hidden = !active;
    this.insertButton.hidden = active || !pendingManualText;
    this.discardButton.hidden = active || !(pendingManualText || error);
    const preview = active ? getPreviewText(this.state) : pendingManualText;
    this.preview.textContent = preview;
    this.preview.hidden = !preview;
    const batch = this.run?.mode === "batch";
    const maxSec = this.run?.maxDurationSeconds || 120;
    this.status.textContent = active
      ? (batch
          ? {
              connecting: "正在请求麦克风并准备录音…",
              recording: `正在录音 · 停止后上传识别（最长 ${maxSec} 秒，可能产生费用）`,
              stopping: "正在打包 WAV 并上传识别，请稍候…",
            }
          : {
              connecting: "正在请求麦克风并连接语音服务…",
              recording: "正在录音 · 由本机麦克风采集，可能产生费用",
              stopping: "正在结束录音，等待尾句定稿…",
            })[phase]
      : error || (pendingManualText ? "草稿未覆盖；以下是已定稿文本，按需插入。" : "");
    this.row.hidden = !(active || error || pendingManualText);
  }

  /** Observe every draft edit, including menu completion/history mutations. */
  draftChanged() {
    this.state = onDraftChanged(this.state, this.getDraft());
  }

  #current(run) {
    return !this.disposed && this.run === run && this.getSession() === run.session;
  }

  toggle() {
    if (this.state.phase === "recording") return this.stop();
    if (this.state.phase === "connecting") return this.cancel();
    if (this.state.phase === "stopping") return;
    this.start();
  }

  start() {
    if (this.disposed || this.run) return;
    if (this.state.pendingManualText) {
      this.state = { ...this.state, error: "请先插入或丢弃上次已定稿文本。" };
      return this.#render();
    }
    const unavailable = this.canRecord?.();
    if (unavailable) {
      this.state = { ...createSpeechState(), phase: "error", error: unavailable };
      return this.#render();
    }
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      this.state = { ...createSpeechState(), phase: "error",
        error: "当前地址不支持麦克风，请使用 HTTPS 或 localhost 安全地址。" };
      return this.#render();
    }
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    if (!AudioContextClass || !window.AudioWorkletNode) {
      this.state = { ...createSpeechState(), phase: "error",
        error: "当前浏览器不支持实时音频采集（AudioWorklet）。" };
      return this.#render();
    }
    if (pageRecordingOwner && pageRecordingOwner !== this) {
      this.state = { ...createSpeechState(), phase: "error",
        error: "另一个对话正在听写，请先停止或取消。" };
      return this.#render();
    }
    const run = {
      id: recordingId(), session: this.getSession(), cursor: this.getCursor(),
      context: null, stream: null, socket: null, node: null, source: null, gain: null,
      timers: new Set(), sentSamples: 0, stopSent: false, capturedTextChars: 0,
      mode: "realtime", maxDurationSeconds: 180,
    };
    pageRecordingOwner = this;
    this.run = run;
    this.state = beginRecording(this.state, {
      sessionId: run.session, recordingId: run.id, draftText: this.getDraft(),
    });
    // Resume MUST be invoked synchronously in the button's user gesture, not
    // after the async permission prompt or WebSocket handshake.
    let resumed, requested;
    try {
      run.context = new AudioContextClass();
      resumed = run.context.resume();
      requested = navigator.mediaDevices.getUserMedia({ audio: true, video: false });
    } catch (error) {
      if (resumed) Promise.resolve(resumed).catch(() => {});
      this.#fail(run, microphoneError(error));
      return;
    }
    this.#render();
    // An allow response after we cancel/switch must never retain its tracks.
    const streamReady = requested.then((stream) => {
      if (!this.#current(run)) {
        for (const track of stream.getTracks()) track.stop();
        return false;
      }
      run.stream = stream;
      return true;
    });
    void this.#connect(run, resumed, streamReady);
  }

  async #connect(run, resumed, streamReady) {
    try {
      const [haveStream] = await Promise.all([streamReady, resumed]);
      if (!haveStream || !this.#current(run)) return;
      if (!run.stream.getAudioTracks().some((track) => track.readyState === "live")) {
        this.#fail(run, "麦克风设备已断开，请重试。");
        return;
      }
      if (!run.context.audioWorklet) throw new Error("AudioWorklet unavailable");
      await run.context.audioWorklet.addModule(new URL("./speech_worklet.js", import.meta.url));
      if (!this.#current(run)) return;
      for (const track of run.stream.getAudioTracks()) {
        track.addEventListener("ended", () => {
          if (this.#current(run) && this.state.phase !== "stopping") {
            this.#fail(run, "麦克风设备已断开，听写已停止。");
          }
        }, { once: true });
      }
      const url = new URL("/ws/speech", location.href);
      url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
      const socket = run.socket = new WebSocket(url);
      const readyTimer = this.#timer(run, READY_TIMEOUT_MS, "连接语音服务超时，录音已释放。");
      socket.onopen = () => {
        if (!this.#current(run)) return;
        try {
          socket.send(JSON.stringify({ type: "start", session: run.session, recordingId: run.id }));
        } catch {
          this.#fail(run, "语音连接无法开始。");
        }
      };
      socket.onmessage = (event) => {
        if (!this.#current(run)) return;
        if (typeof event.data !== "string" || event.data.length > MAX_TRANSCRIPT_CHARS) {
          this.#fail(run, "语音服务响应格式异常或超限。");
          return;
        }
        let msg;
        try { msg = JSON.parse(event.data); } catch { this.#fail(run, "语音服务响应格式异常。"); return; }
        if (!msg || msg.recordingId !== run.id) return;
        if (msg.type === "ready") {
          if (this.state.phase !== "connecting") return;
          this.#clearTimer(run, readyTimer);
          run.mode = msg.mode === "batch" ? "batch" : "realtime";
          if (Number.isFinite(Number(msg.maxDurationSeconds)) && Number(msg.maxDurationSeconds) > 5) {
            run.maxDurationSeconds = Math.floor(Number(msg.maxDurationSeconds));
          }
          try { this.#startAudio(run); }
          catch { this.#fail(run, "无法启动麦克风音频处理器。"); }
        } else if (msg.type === "partial" || msg.type === "final") {
          if (typeof msg.itemId !== "string" || msg.itemId.length > 1024 ||
              typeof msg.text !== "string" || run.capturedTextChars + msg.text.length > MAX_TRANSCRIPT_CHARS * 8) {
            this.#fail(run, "语音转写结果超限。");
            return;
          }
          // Bound memory even if upstream sends endless replacements of tiny partials.
          run.capturedTextChars += msg.text.length;
          if (this.state.order.length >= 4096 && !Object.hasOwn(this.state.segments, msg.itemId)) {
            this.#fail(run, "语音分句数量超限。");
            return;
          }
          this.state = (msg.type === "partial" ? onSpeechPartial : onSpeechFinal)(this.state, msg);
          this.#render();
        } else if (msg.type === "closed") {
          this.#onClosed(run, msg);
        } else if (msg.type === "error") {
          this.#fail(run, typeof msg.message === "string" ? msg.message.slice(0, 300) : "语音识别服务异常。",
            typeof msg.finalText === "string" ? msg.finalText : undefined);
        }
      };
      socket.onerror = () => {
        if (this.#current(run)) this.#fail(run, "语音连接异常，请检查网络及服务设置。");
      };
      socket.onclose = () => {
        if (this.#current(run)) this.#fail(run, "语音连接意外断开。");
      };
    } catch (error) {
      if (this.#current(run)) this.#fail(run, microphoneError(error));
    }
  }

  #timer(run, ms, error) {
    const timer = setTimeout(() => {
      run.timers.delete(timer);
      if (this.#current(run)) this.#fail(run, error);
    }, ms);
    run.timers.add(timer);
    return timer;
  }

  #clearTimer(run, timer) {
    clearTimeout(timer);
    run.timers.delete(timer);
  }

  #startAudio(run) {
    const context = run.context;
    run.source = context.createMediaStreamSource(run.stream);
    run.node = new AudioWorkletNode(context, "xsgent-speech-pcm16", {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1],
    });
    run.gain = context.createGain();
    run.gain.gain.value = 0;
    run.node.onprocessorerror = () => {
      if (this.#current(run)) this.#fail(run, "音频处理器异常，已停止听写。");
    };
    run.node.port.onmessage = ({ data }) => {
      if (!this.#current(run)) return;
      if (data instanceof ArrayBuffer) {
        if (run.stopSent || !["recording", "stopping"].includes(this.state.phase)) return;
        const socket = run.socket;
        const bytes = data.byteLength;
        if (!bytes || bytes > 2560 || bytes % 2 ||
            socket.readyState !== WebSocket.OPEN || socket.bufferedAmount + bytes > QUEUE_LIMIT) {
          this.#fail(run, "音频发送拥塞或帧异常，已停止听写。");
          return;
        }
        try {
          socket.send(data);
          run.sentSamples += bytes / 2;
          run.node?.port.postMessage({ type: "ack", bytes });
        } catch { this.#fail(run, "发送音频失败。"); }
      } else if (data?.type === "overflow") {
        this.#fail(run, "音频采集队列拥塞，已停止听写。");
      } else if (data?.type === "flushed" && this.state.phase === "stopping" && !run.stopSent) {
        if (!Number.isInteger(data.samples) || data.samples !== run.sentSamples) {
          this.#fail(run, "尾帧未完整发送，已停止听写。");
          return;
        }
        for (const timer of run.timers) clearTimeout(timer);
        run.timers.clear();
        this.#releaseAudio(run);
        try {
          if (run.socket.readyState !== WebSocket.OPEN) throw new Error("socket closed");
          run.socket.send(JSON.stringify({ type: "stop", recordingId: run.id }));
          run.stopSent = true;
          const closeTimeout = run.mode === "batch" ? CLOSE_TIMEOUT_MS_BATCH : CLOSE_TIMEOUT_MS;
          const timeoutMsg = run.mode === "batch"
            ? "等待语音识别响应超时，请稍后重试。"
            : "等待最后定稿超时，可手动插入已定稿文本。";
          this.#timer(run, closeTimeout, timeoutMsg);
        } catch { this.#fail(run, "无法完成语音停止握手。"); }
      }
    };
    this.state = onSpeechReady(this.state, run.id);
    run.source.connect(run.node);
    run.node.connect(run.gain);
    run.gain.connect(context.destination);
    // Successful ready is the only path that connects the microphone to the worklet.
    const limitMs = run.mode === "batch"
      ? Math.min(CLIENT_RECORDING_LIMIT_MS, Math.max(5_000, (run.maxDurationSeconds - 2) * 1000))
      : CLIENT_RECORDING_LIMIT_MS;
    const timer = setTimeout(() => { if (this.#current(run)) this.stop(); }, limitMs);
    run.timers.add(timer);
    this.#render();
  }

  stop() {
    const run = this.run;
    if (!run || !this.#current(run) || this.state.phase !== "recording") return;
    this.state = requestSpeechStop(this.state, run.id);
    for (const timer of run.timers) clearTimeout(timer);
    run.timers.clear();
    // Release hardware now; keep the silent context alive through Worklet tail ACK.
    this.#stopTracks(run);
    try {
      run.node.port.postMessage({ type: "flush" });
      this.#timer(run, FLUSH_TIMEOUT_MS, "录音尾帧处理超时，可手动插入已定稿文本。");
    } catch { this.#fail(run, "无法完成录音尾帧处理。"); return; }
    this.#render();
  }

  #onClosed(run, message) {
    this.draftChanged();
    if (this.canAutoInsert && !this.canAutoInsert()) {
      this.state = { ...this.state, draftEditedDuringRecording: true };
    }
    const reason = message.reason === "completed" && !run.stopSent ? "unexpected" : message.reason;
    const result = onSpeechClosed(this.state, {
      recordingId: run.id, reason: typeof reason === "string" ? reason : "unexpected",
      finalText: typeof message.finalText === "string" ? message.finalText : undefined,
    });
    this.run = null;
    this.state = result.state;
    this.#cleanup(run, false);
    if (result.autoInsertText && this.getSession() === run.session) {
      // Automatic insertion uses the original caret, not the current focus.
      this.insert(result.autoInsertText, run.cursor);
    }
    this.#render();
  }

  #fail(run, message, finalText) {
    if (!this.#current(run)) return;
    this.run = null;
    this.state = onSpeechDisconnected(this.state, run.id, message, finalText);
    this.#cleanup(run, true);
    this.#render();
  }

  #stopTracks(run) {
    for (const track of run.stream?.getTracks() || []) {
      try { track.stop(); } catch { /* best-effort release */ }
    }
    run.stream = null;
  }

  #releaseAudio(run) {
    this.#stopTracks(run);
    for (const node of [run.source, run.node, run.gain]) {
      try { node?.disconnect(); } catch { /* already disconnected */ }
    }
    if (run.node) {
      run.node.port.onmessage = null;
      run.node.onprocessorerror = null;
      try { run.node.port.close(); } catch { /* already closed */ }
    }
    const context = run.context;
    if (context && context.state !== "closed") {
      try { Promise.resolve(context.close()).catch(() => {}); } catch { /* already closed */ }
    }
    run.node = run.source = run.gain = run.context = null;
  }

  #cleanup(run, cancel) {
    if (pageRecordingOwner === this) pageRecordingOwner = null;
    for (const timer of run.timers) clearTimeout(timer);
    run.timers.clear();
    this.#releaseAudio(run);
    const socket = run.socket;
    if (socket) {
      if (cancel && socket.readyState === WebSocket.OPEN && socket.bufferedAmount < QUEUE_LIMIT) {
        try { socket.send(JSON.stringify({ type: "cancel", recordingId: run.id })); }
        catch { /* close still aborts server-side */ }
      }
      socket.onopen = socket.onmessage = socket.onerror = socket.onclose = null;
      try { socket.close(); } catch { /* already closed */ }
      run.socket = null;
    }
  }

  insertManual() {
    const text = this.state.pendingManualText;
    if (this.run || !text || this.disposed) return;
    const unavailable = this.canRecord?.();
    if (unavailable) {
      this.state = { ...this.state, error: unavailable };
      return this.#render();
    }
    this.state = createSpeechState();
    this.insert(text, this.getCursor());
    this.#render();
  }

  /** Invalidates old callbacks before touching resource handles. */
  cancel() {
    const run = this.run;
    this.run = null;
    this.state = cancelOrSwitchSession();
    if (run) this.#cleanup(run, true);
    this.#render();
  }

  destroy() {
    this.cancel();
    this.disposed = true;
    this.api.removeEventListener("close", this.onDisconnect);
    window.removeEventListener("pagehide", this.onPageHide);
  }
}
