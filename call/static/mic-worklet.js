// Captures the mic, downsamples to 16 kHz mono 16-bit PCM, and posts 100 ms chunks plus a level
// (0..1) for the on-screen meter. A box filter over each output sample's input window is enough
// anti-aliasing for speech.
class MicProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000;
    this.next = this.ratio;
    this.pos = 0;
    this.acc = 0;
    this.cnt = 0;
    this.out = new Int16Array(1600);
    this.n = 0;
    this.energy = 0;
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      this.acc += ch[i];
      this.cnt++;
      this.pos++;
      if (this.pos >= this.next) {
        const v = Math.max(-1, Math.min(1, this.acc / this.cnt));
        this.out[this.n++] = v < 0 ? v * 0x8000 : v * 0x7fff;
        this.energy += v * v;
        this.acc = 0;
        this.cnt = 0;
        this.next += this.ratio;
        if (this.n === this.out.length) {
          const level = Math.min(1, Math.sqrt(this.energy / this.n) * 6);
          this.port.postMessage({ pcm: this.out.buffer, level }, [this.out.buffer]);
          this.out = new Int16Array(1600);
          this.n = 0;
          this.energy = 0;
        }
      }
    }
    if (this.pos > 1e9) { this.pos -= 1e9; this.next -= 1e9; }
    return true;
  }
}

registerProcessor("mic-processor", MicProcessor);
