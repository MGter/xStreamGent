/** 0045 browser microphone capture. The pure framer handles hardware sample
 * rates, interpolation, PCM16 LE quantization and a once-only exact tail. */
import { SpeechPcm16Framer } from "./speech_pcm.js";

const MAX_UNACKNOWLEDGED_BYTES = 512 * 1024;

class SpeechPcm16Processor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.unacknowledged = 0;
    this.failed = false;
    this.finished = false;
    this.framer = new SpeechPcm16Framer(sampleRate, (frame) => {
      if (this.failed) return;
      if (this.unacknowledged + frame.byteLength > MAX_UNACKNOWLEDGED_BYTES) {
        this.failed = true;
        this.port.postMessage({ type: "overflow" });
        return;
      }
      this.unacknowledged += frame.byteLength;
      this.port.postMessage(frame, [frame]);
    });
    this.port.onmessage = ({ data }) => {
      if (data?.type === "ack" && Number.isInteger(data.bytes) && data.bytes > 0) {
        this.unacknowledged = Math.max(0, this.unacknowledged - data.bytes);
      } else if (data?.type === "flush" && !this.finished && !this.failed) {
        this.finished = true;
        const samples = this.framer.flush();
        // MessagePort ordering guarantees all PCM frames precede this ACK.
        if (!this.failed) this.port.postMessage({ type: "flushed", samples });
      }
    };
  }

  process(inputs) {
    // Audio graph remains silent; only input frames are transferred to main.
    if (!this.finished && !this.failed) this.framer.push(inputs[0]);
    return true; // keep the port alive through final flush/ACK and caller cleanup
  }
}

registerProcessor("xsgent-speech-pcm16", SpeechPcm16Processor);
