/**
 * 0045 实时语音采集 AudioWorkletProcessor：
 * - 多声道混为单声道；
 * - 按浏览器实际硬件 sampleRate（兼容 48kHz / 44.1kHz / 16kHz）动态线性重采样至 16kHz；
 * - 输出 80ms（1280 采样点 / 2560 字节）PCM16 小端分片，保留静音以支持服务端自动断句。
 */

const TARGET_SAMPLE_RATE = 16000;
const CHUNK_SAMPLES = 1280; // 80ms @ 16kHz

class SpeechPcm16Processor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._buffer = new Int16Array(CHUNK_SAMPLES);
    this._offset = 0;
    this._phase = 0;
  }

  /**
   * @param {Float32Array[][]} inputs
   * @returns {boolean}
   */
  process(inputs) {
    const input = inputs[0];
    if (!input || input.length === 0) {
      return true;
    }
    const ch0 = input[0];
    if (!ch0 || ch0.length === 0) {
      return true;
    }
    const channels = input.length;
    const frames = ch0.length;
    const ratio = sampleRate / TARGET_SAMPLE_RATE;

    // 单声道混合
    const mono = new Float32Array(frames);
    for (let i = 0; i < frames; i++) {
      let sum = 0;
      for (let c = 0; c < channels; c++) {
        sum += input[c][i] || 0;
      }
      mono[i] = sum / channels;
    }

    // 线性重采样至 16kHz 并量化为 PCM16 小端
    let pos = this._phase;
    while (pos < frames) {
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const s0 = mono[idx];
      const s1 = idx + 1 < frames ? mono[idx + 1] : s0;
      const sample = Math.max(-1, Math.min(1, s0 + (s1 - s0) * frac));
      this._buffer[this._offset++] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
      if (this._offset >= CHUNK_SAMPLES) {
        const out = new Int16Array(this._buffer);
        this.port.postMessage(out.buffer, [out.buffer]);
        this._offset = 0;
      }
      pos += ratio;
    }
    this._phase = pos - frames;
    return true;
  }
}

registerProcessor("xsgent-speech-pcm16", SpeechPcm16Processor);
