import assert from "node:assert/strict";
import test from "node:test";
import { PCM_FRAME_SAMPLES, SpeechPcm16Framer } from "../../src/xsgent/web/static/js/speech_pcm.js";

function samples(frames) {
  return frames.flatMap((buffer) => {
    const view = new DataView(buffer);
    return Array.from({ length: view.byteLength / 2 }, (_, i) => view.getInt16(i * 2, true));
  });
}
function quantize(value) {
  const v = Math.max(-1, Math.min(1, value));
  return Math.round(v * (v < 0 ? 32768 : 32767));
}
function reference(channels, rate) {
  const count = channels[0].length;
  const mono = Float32Array.from(channels[0], (_, i) =>
    channels.reduce((sum, channel) => sum + channel[i], 0) / channels.length);
  return Array.from({ length: Math.ceil(count * 16000 / rate) }, (_, i) => {
    const pos = i * rate / 16000;
    const left = Math.floor(pos);
    const a = mono[left];
    const b = mono[Math.min(left + 1, count - 1)];
    return quantize(a + (b - a) * (pos - left));
  });
}

for (const rate of [16000, 44100, 48000, 8000]) {
  test(`PCM framing is exact across arbitrary audio blocks and flush at ${rate} Hz`, () => {
    const count = Math.floor(rate * 0.237) + 11;
    const left = Float32Array.from({ length: count }, (_, i) => Math.sin(i / 17) * 0.8);
    const right = Float32Array.from({ length: count }, (_, i) => Math.cos(i / 23) * 0.2);
    const frames = [];
    const framer = new SpeechPcm16Framer(rate, (frame) => frames.push(frame));
    // Deliberately irregular partitions, including one-sample blocks.
    const widths = [1, 128, 37, 256, 3, 192];
    for (let base = 0, i = 0; base < count; i++) {
      const end = Math.min(count, base + widths[i % widths.length]);
      framer.push([left.subarray(base, end), right.subarray(base, end)]);
      base = end;
    }
    const expected = reference([left, right], rate);
    assert.equal(framer.flush(), expected.length);
    assert.deepEqual(samples(frames), expected);
    assert(frames.slice(0, -1).every((frame) => frame.byteLength === PCM_FRAME_SAMPLES * 2));
    assert.equal(frames.at(-1).byteLength, (expected.length % PCM_FRAME_SAMPLES || PCM_FRAME_SAMPLES) * 2);
    const emitted = frames.length;
    framer.flush();
    framer.push([new Float32Array(128)]);
    assert.equal(frames.length, emitted, "no output after flush");
  });
}

test("signed PCM16 little-endian, exact silence and no padding", () => {
  const frames = [];
  const framer = new SpeechPcm16Framer(16000, (frame) => frames.push(frame));
  framer.push([new Float32Array([-1, 1, 0, 0.5, -0.5])]);
  assert.equal(frames.length, 0);
  assert.equal(framer.flush(), 5);
  assert.deepEqual([...new Uint8Array(frames[0])], [0, 128, 255, 127, 0, 0, 0, 64, 0, 192]);
  const empty = new SpeechPcm16Framer(16000, () => assert.fail("empty flush emitted PCM"));
  assert.equal(empty.flush(), 0);
});

test("actual worklet emits tail before one flushed ACK, and bounds unacknowledged queue", async () => {
  let Processor;
  const messages = [];
  globalThis.AudioWorkletProcessor = class {
    constructor() { this.port = { postMessage: (value) => messages.push(value), onmessage: null }; }
  };
  globalThis.sampleRate = 48000;
  globalThis.registerProcessor = (name, cls) => {
    assert.equal(name, "xsgent-speech-pcm16");
    Processor = cls;
  };
  try {
    await import("../../src/xsgent/web/static/js/speech_worklet.js");
    const worklet = new Processor();
    worklet.process([[new Float32Array(3840 + 30)]]);
    worklet.port.onmessage({ data: { type: "flush" } });
    worklet.port.onmessage({ data: { type: "flush" } });
    worklet.process([[new Float32Array(3840)]]);
    assert.deepEqual(messages.map((message) =>
      message instanceof ArrayBuffer ? message.byteLength : message),
    [2560, 20, { type: "flushed", samples: 1290 }]);

    messages.length = 0;
    const stalled = new Processor();
    for (let i = 0; i < 300; i++) stalled.process([[new Float32Array(3840)]]);
    const delivered = messages.filter((message) => message instanceof ArrayBuffer);
    assert(delivered.reduce((sum, frame) => sum + frame.byteLength, 0) <= 512 * 1024);
    assert.equal(messages.filter((message) => message.type === "overflow").length, 1);
    stalled.port.onmessage({ data: { type: "flush" } });
    assert(!messages.some((message) => message.type === "flushed"));
  } finally {
    delete globalThis.AudioWorkletProcessor;
    delete globalThis.sampleRate;
    delete globalThis.registerProcessor;
  }
});
