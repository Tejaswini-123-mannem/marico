class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const { targetRate } = options.processorOptions;
    this.ratio = sampleRate / targetRate;
    this.remaining = this.ratio;
    this.sum = 0;
    this.frameSize = Math.round(targetRate * 0.02);
    this.frame = new DataView(new ArrayBuffer(this.frameSize * 2));
    this.offset = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (const input of channel) {
      let inputRemaining = 1;
      while (inputRemaining > 0) {
        const width = Math.min(this.remaining, inputRemaining);
        this.sum += input * width;
        this.remaining -= width;
        inputRemaining -= width;
        if (this.remaining > 0.000001) continue;

        const sample = Math.max(-1, Math.min(1, this.sum / this.ratio));
        this.frame.setInt16(this.offset, sample * (sample < 0 ? 32768 : 32767), true);
        this.offset += 2;
        this.remaining = this.ratio;
        this.sum = 0;
        if (this.offset === this.frame.byteLength) {
          const buffer = this.frame.buffer;
          this.port.postMessage(buffer, [buffer]);
          this.frame = new DataView(new ArrayBuffer(this.frameSize * 2));
          this.offset = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("marico-pcm-capture", PcmCaptureProcessor);
