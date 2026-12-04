class TalkCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame = new ArrayBuffer(960 * 2);
    this.samples = new DataView(this.frame);
    this.offset = 0;
  }

  process(inputs) {
    const input = inputs[0]?.[0];
    if (!input) return true;
    for (const sample of input) {
      const scaled = Math.round(Math.max(-1, Math.min(1, sample)) * 32767);
      this.samples.setInt16(this.offset, scaled, true);
      this.offset += 2;
      if (this.offset === this.frame.byteLength) {
        this.port.postMessage(this.frame, [this.frame]);
        this.frame = new ArrayBuffer(960 * 2);
        this.samples = new DataView(this.frame);
        this.offset = 0;
      }
    }
    return true;
  }
}

registerProcessor('talk-capture', TalkCapture);
