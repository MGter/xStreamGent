// Deterministic, partition-independent mono PCM16 framing for the speech worklet.
// No browser globals; the synthetic signal tests exercise these exact routines.
export const TARGET_SAMPLE_RATE = 16000;
export const PCM_FRAME_SAMPLES = 1280; // 80 ms at 16 kHz

/** A streaming linear resampler. Positions are derived from output sample
 *  indexes instead of accumulating fractional phase; interpolation spanning
 *  two input blocks uses the previous block's last sample. On flush only the
 *  final fractional position(s) are extended with the last acquired sample.
 */
export class SpeechPcm16Framer {
  constructor(inputRate, emitFrame) {
    if (!Number.isFinite(inputRate) || inputRate < 8000 || inputRate > 192000) {
      throw new RangeError("Unsupported input sample rate");
    }
    this.inputRate = inputRate;
    this.emitFrame = emitFrame;
    this.inputSamples = 0;
    this.outputSamples = 0;
    this.previousSample = 0;
    this.buffer = new ArrayBuffer(PCM_FRAME_SAMPLES * 2);
    this.view = new DataView(this.buffer);
    this.offset = 0;
    this.flushed = false;
  }

  #sample(value) {
    const normalized = Number.isFinite(value) ? Math.max(-1, Math.min(1, value)) : 0;
    const quantized = Math.round(normalized * (normalized < 0 ? 0x8000 : 0x7fff));
    this.view.setInt16(this.offset * 2, quantized, true); // wire format is explicitly little-endian
    this.offset++;
    this.outputSamples++;
    if (this.offset === PCM_FRAME_SAMPLES) {
      const full = this.buffer;
      this.buffer = new ArrayBuffer(PCM_FRAME_SAMPLES * 2);
      this.view = new DataView(this.buffer);
      this.offset = 0;
      this.emitFrame(full);
    }
  }

  /** Consume a block of planar Float32Array channels, including silence. */
  push(channels) {
    if (this.flushed || !channels?.length) return;
    const frames = channels[0]?.length ?? 0;
    if (!frames) return;
    const mono = new Float32Array(frames);
    for (let i = 0; i < frames; i++) {
      let sum = 0;
      for (const ch of channels) {
        const value = ch?.[i];
        sum += Number.isFinite(value) ? value : 0;
      }
      mono[i] = sum / channels.length;
    }
    const base = this.inputSamples;
    const end = base + frames;
    while (true) {
      const position = this.outputSamples * this.inputRate / TARGET_SAMPLE_RATE;
      const index = Math.floor(position);
      const fraction = position - index;
      if (index >= end || (fraction !== 0 && index + 1 >= end)) break;
      // At most one previous input sample is needed for fractional interpolation.
      const left = index < base ? this.previousSample : mono[index - base];
      const right = fraction === 0 ? left : mono[index + 1 - base];
      this.#sample(left + (right - left) * fraction);
    }
    this.inputSamples = end;
    this.previousSample = mono[frames - 1];
  }

  /** Idempotently emit the exact final partial frame, without adding 80 ms padding. */
  flush() {
    if (this.flushed) return this.outputSamples;
    this.flushed = true;
    // Output sample positions strictly before the end of the acquired audio.
    const targetCount = Math.ceil(this.inputSamples * TARGET_SAMPLE_RATE / this.inputRate);
    while (this.outputSamples < targetCount) this.#sample(this.previousSample);
    if (this.offset) {
      const tail = this.buffer.slice(0, this.offset * 2);
      this.offset = 0;
      this.emitFrame(tail);
    }
    return this.outputSamples;
  }
}
