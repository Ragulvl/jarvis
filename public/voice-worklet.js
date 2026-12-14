// AudioWorkletProcessor for JARVIS full-duplex WebView2 Live Voice.
// Capture path: OS hardware rate (e.g. 48 kHz) -> anti-aliased 16 kHz mono 20 ms int16 frames.
// Playback path: 24 kHz mono int16 from Gemini -> smooth linear interpolation to OS rate,
// with < 5 ms epoch-fenced ring-buffer flush on server/user interruption.

class JarvisVoiceWorklet extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const po = (options && options.processorOptions) || {};
    this.targetMicRate = po.targetMicRate || 16000;
    this.speakerRate = po.speakerRate || 24000;
    this.micFrameSamples = po.micFrameSamples || 320; // 20 ms at 16 kHz

    // Playback queue: FIFO of { data: Int16Array, offset: number, epoch: number }
    this.playQueue = [];
    this.queuedSamples = 0;
    this.maxQueuedSamples = this.speakerRate * 45; // 45s burst capacity so fast-delivered greetings never drop/overwrite
    this.prebufferSamples =
      typeof po.prebufferSamples === "number" ? po.prebufferSamples : Math.round(this.speakerRate * 0.12); // ~120 ms start-of-turn jitter cushion
    this.maxPrebufferBlocks = Math.max(1, Math.ceil((0.18 * sampleRate) / 128));
    this.buffering = false;
    this.bufferWaitBlocks = 0;
    this.minEpoch = 0;
    this.rxAudioBytes = 0;
    this.samplesPlayed = 0;
    this.droppedAudioPackets = 0;
    this.outPhase = 0;
    this.curSample = 0;
    this.nextSample = 0;
    this.haveCur = false;
    this.haveNext = false;
    this.wasPlaying = false;

    // Capture DSP state: 70 Hz Butterworth high-pass + phase-continuous windowed-sinc FIR -> 16 kHz int16
    const hpFc = 70.0;
    const hpW0 = (2.0 * Math.PI * hpFc) / sampleRate;
    const hpCos = Math.cos(hpW0);
    const hpAlpha = Math.sin(hpW0) / (2.0 * Math.SQRT1_2);
    const hpA0 = 1.0 + hpAlpha;
    this.hpB0 = ((1.0 + hpCos) * 0.5) / hpA0;
    this.hpB1 = -(1.0 + hpCos) / hpA0;
    this.hpB2 = ((1.0 + hpCos) * 0.5) / hpA0;
    this.hpA1 = (-2.0 * hpCos) / hpA0;
    this.hpA2 = (1.0 - hpAlpha) / hpA0;
    this.hpX1 = 0;
    this.hpX2 = 0;
    this.hpY1 = 0;
    this.hpY2 = 0;

    const inRate = Math.max(1, Math.round(sampleRate));
    const outRate = Math.max(1, Math.round(this.targetMicRate));
    const gcd = (a, b) => (b === 0 ? a : gcd(b, a % b));
    const g = gcd(inRate, outRate);
    this.stepNum = Math.round(inRate / g);
    this.stepDen = Math.round(outRate / g);
    this.phaseNum = this.stepDen; // exact rational accumulator -> zero drift over arbitrary 128-sample blocks
    this.resampRatio = sampleRate / this.targetMicRate;
    this.halfWidth =
      inRate === outRate ? 0 : Math.max(12, Math.min(24, Math.ceil(6 * Math.max(1, this.resampRatio))));
    this.fcNorm = 0.43 * Math.min(1.0, this.targetMicRate / sampleRate);
    this.histLen = Math.max(8, this.halfWidth * 2 + 4);
    this.ring = new Float32Array(this.histLen);
    this.ringPos = 0;
    this.fixedKernel = null;
    if (this.stepDen === 1 && this.halfWidth > 0) {
      const kLen = this.halfWidth * 2 + 1;
      const k = new Float32Array(kLen);
      const R = this.halfWidth + 1;
      let wSum = 0;
      for (let L = 0; L < kLen; L++) {
        const d = L - this.halfWidth;
        const sinc =
          Math.abs(d) < 1e-6 ? 2.0 * this.fcNorm : Math.sin(2.0 * Math.PI * this.fcNorm * d) / (Math.PI * d);
        const u = d / R;
        const win = 0.42 + 0.5 * Math.cos(Math.PI * u) + 0.08 * Math.cos(2.0 * Math.PI * u);
        const w = sinc * win;
        k[L] = w;
        wSum += w;
      }
      if (wSum > 1e-9) {
        for (let L = 0; L < kLen; L++) k[L] /= wSum;
      }
      this.fixedKernel = k;
    }

    this.frameBuf = new Int16Array(this.micFrameSamples);
    this.frameIdx = 0;

    this.port.onmessage = (ev) => {
      const msg = ev.data;
      if (!msg) return;
      if (msg.type === "audio" && msg.pcm) {
        const ep = msg.epoch || 0;
        if (ep < this.minEpoch) {
          this.droppedAudioPackets += 1;
          return;
        }
        const samples = new Int16Array(msg.pcm);
        if (!samples.length) return;
        const startingFromIdle =
          !this.buffering && !this.wasPlaying && this.queuedSamples === 0 && !this.haveCur && !this.haveNext;
        if (startingFromIdle && this.prebufferSamples > 0) {
          this.buffering = true;
          this.bufferWaitBlocks = 0;
        }
        this.rxAudioBytes += msg.pcm.byteLength || samples.byteLength || 0;
        while (this.queuedSamples + samples.length > this.maxQueuedSamples && this.playQueue.length) {
          const dropped = this.playQueue.shift();
          this.queuedSamples -= dropped.data.length - dropped.offset;
          this.droppedAudioPackets += 1;
        }
        this.playQueue.push({ data: samples, offset: 0, epoch: ep });
        this.queuedSamples += samples.length;
        if (this.buffering && this.queuedSamples >= this.prebufferSamples) {
          this.buffering = false;
          this.bufferWaitBlocks = 0;
        }
      } else if (msg.type === "flush") {
        if (typeof msg.minEpoch === "number") {
          this.minEpoch = msg.reset ? msg.minEpoch : Math.max(this.minEpoch, msg.minEpoch);
        }
        this.playQueue.length = 0;
        this.queuedSamples = 0;
        this.buffering = false;
        this.bufferWaitBlocks = 0;
        this.outPhase = 0;
        this.curSample = 0;
        this.nextSample = 0;
        this.haveCur = false;
        this.haveNext = false;
        if (this.wasPlaying) {
          this.wasPlaying = false;
          this.port.postMessage({
            type: "playback_state",
            playing: false,
            queuedMs: 0,
            queuedSamples: 0,
            rxAudioBytes: this.rxAudioBytes,
            samplesPlayed: this.samplesPlayed,
            droppedAudioPackets: this.droppedAudioPackets,
          });
        }
      } else if (msg.type === "sync" && typeof msg.minEpoch === "number") {
        if (msg.reset) {
          // Adopt backend generation directly on reset; keep buffered samples only if same active generation already has audio.
          const sameActiveEpochWithAudio = msg.minEpoch === this.minEpoch && this.rxAudioBytes > 0;
          this.minEpoch = msg.minEpoch;
          if (!sameActiveEpochWithAudio) {
            this.rxAudioBytes = 0;
            this.samplesPlayed = 0;
            this.droppedAudioPackets = 0;
            this.playQueue.length = 0;
            this.queuedSamples = 0;
            this.buffering = false;
            this.bufferWaitBlocks = 0;
            this.outPhase = 0;
            this.curSample = 0;
            this.nextSample = 0;
            this.haveCur = false;
            this.haveNext = false;
            if (this.wasPlaying) {
              this.wasPlaying = false;
              this.port.postMessage({
                type: "playback_state",
                playing: false,
                queuedMs: 0,
                queuedSamples: 0,
                rxAudioBytes: 0,
                samplesPlayed: 0,
                droppedAudioPackets: 0,
              });
            }
          }
        } else {
          this.minEpoch = msg.authoritative ? msg.minEpoch : Math.max(this.minEpoch, msg.minEpoch);
          if (this.playQueue.length && this.playQueue[0].epoch < this.minEpoch) {
            const kept = [];
            let keptSamples = 0;
            for (const c of this.playQueue) {
              if (c.epoch < this.minEpoch) {
                this.droppedAudioPackets += 1;
              } else {
                kept.push(c);
                keptSamples += c.data.length - c.offset;
              }
            }
            this.playQueue = kept;
            this.queuedSamples = keptSamples;
          }
        }
      }
    };
  }

  _popSpeakerSample() {
    while (this.playQueue.length) {
      const head = this.playQueue[0];
      if (head.epoch < this.minEpoch) {
        this.queuedSamples -= head.data.length - head.offset;
        this.droppedAudioPackets += 1;
        this.playQueue.shift();
        continue;
      }
      if (head.offset < head.data.length) {
        const v = head.data[head.offset++] / 32768.0;
        this.queuedSamples = Math.max(0, this.queuedSamples - 1);
        this.samplesPlayed += 1;
        if (head.offset >= head.data.length) {
          this.playQueue.shift();
        }
        return v;
      }
      this.playQueue.shift();
    }
    return null;
  }

  _fillOutput(outChan) {
    if (this.buffering) {
      if (this.queuedSamples >= this.prebufferSamples || ++this.bufferWaitBlocks >= this.maxPrebufferBlocks) {
        this.buffering = false;
        this.bufferWaitBlocks = 0;
      } else {
        outChan.fill(0);
        return false;
      }
    }
    const step = this.speakerRate / sampleRate;
    const len = outChan.length;
    for (let i = 0; i < len; i++) {
      if (!this.haveCur) {
        const s = this._popSpeakerSample();
        if (s === null) {
          outChan[i] = 0;
          continue;
        }
        this.curSample = s;
        this.haveCur = true;
      }
      if (!this.haveNext) {
        const s = this._popSpeakerSample();
        if (s !== null) {
          this.nextSample = s;
          this.haveNext = true;
        }
      }
      if (this.haveNext) {
        outChan[i] = this.curSample + (this.nextSample - this.curSample) * this.outPhase;
        this.outPhase += step;
        while (this.outPhase >= 1.0) {
          this.outPhase -= 1.0;
          this.curSample = this.nextSample;
          const s = this._popSpeakerSample();
          if (s === null) {
            this.haveNext = false;
            this.outPhase = 0;
            break;
          }
          this.nextSample = s;
        }
      } else {
        outChan[i] = this.curSample;
        this.curSample = 0;
        this.haveCur = false;
        this.outPhase = 0;
      }
    }

    const playing = this.queuedSamples > 0 || this.haveCur || this.haveNext;
    if (playing !== this.wasPlaying) {
      this.wasPlaying = playing;
      const queuedMs = Math.round((this.queuedSamples / this.speakerRate) * 1000);
      this.port.postMessage({
        type: "playback_state",
        playing,
        queuedMs,
        queuedSamples: this.queuedSamples,
        rxAudioBytes: this.rxAudioBytes,
        samplesPlayed: this.samplesPlayed,
        droppedAudioPackets: this.droppedAudioPackets,
      });
    }
    return playing;
  }

  _emitMicSample(sampleVal, playing) {
    const clamped = Math.max(-1, Math.min(1, sampleVal));
    const pcm16 = clamped < 0 ? Math.round(clamped * 32768) : Math.round(clamped * 32767);
    this.frameBuf[this.frameIdx++] = pcm16;
    if (this.frameIdx >= this.micFrameSamples) {
      let sumSq = 0;
      for (let j = 0; j < this.micFrameSamples; j++) {
        const x = this.frameBuf[j];
        sumSq += x * x;
      }
      const rms = Math.sqrt(sumSq / this.micFrameSamples);
      const buf = this.frameBuf.buffer.slice(0);
      this.port.postMessage(
        {
          type: "mic_frame",
          pcm: buf,
          rms,
          playing,
          queuedSamples: this.queuedSamples,
          rxAudioBytes: this.rxAudioBytes,
          samplesPlayed: this.samplesPlayed,
          droppedAudioPackets: this.droppedAudioPackets,
        },
        [buf],
      );
      this.frameIdx = 0;
    }
  }

  _evalSincAt(frac) {
    const histLen = this.histLen;
    if (this.fixedKernel) {
      const k = this.fixedKernel;
      const kLen = k.length;
      let acc = 0;
      let idx = this.ringPos - 1;
      if (idx < 0) idx += histLen;
      for (let L = 0; L < kLen; L++) {
        acc += this.ring[idx] * k[L];
        if (--idx < 0) idx = histLen - 1;
      }
      return acc;
    }
    const hw = this.halfWidth;
    const centerLag = hw + frac;
    const R = hw + 1;
    const nTaps = hw * 2 + 2;
    let acc = 0;
    let wSum = 0;
    let idx = this.ringPos - 1;
    if (idx < 0) idx += histLen;
    for (let L = 0; L < nTaps; L++) {
      const d = L - centerLag;
      const u = d / R;
      if (Math.abs(u) < 1.0) {
        const sinc =
          Math.abs(d) < 1e-6 ? 2.0 * this.fcNorm : Math.sin(2.0 * Math.PI * this.fcNorm * d) / (Math.PI * d);
        const win = 0.42 + 0.5 * Math.cos(Math.PI * u) + 0.08 * Math.cos(2.0 * Math.PI * u);
        const w = sinc * win;
        acc += this.ring[idx] * w;
        wSum += w;
      }
      if (--idx < 0) idx = histLen - 1;
    }
    if (wSum > 1e-9) return acc / wSum;
    let fallbackIdx = this.ringPos - 1 - hw;
    while (fallbackIdx < 0) fallbackIdx += histLen;
    return this.ring[fallbackIdx];
  }

  _pushMicBlock(inGroup, playing) {
    if (!inGroup || !inGroup.length || !inGroup[0] || !inGroup[0].length) return;
    const chCount = inGroup.length;
    const n = inGroup[0].length;
    const bypass = this.halfWidth === 0;
    const b0 = this.hpB0;
    const b1 = this.hpB1;
    const b2 = this.hpB2;
    const a1 = this.hpA1;
    const a2 = this.hpA2;
    for (let i = 0; i < n; i++) {
      let x = inGroup[0][i];
      if (chCount > 1) {
        for (let c = 1; c < chCount; c++) {
          x += inGroup[c] ? inGroup[c][i] : 0;
        }
        x /= chCount;
      }
      // 70 Hz 2nd-order Butterworth high-pass (removes DC offset and sub-bass desk/fan rumble)
      const y = b0 * x + b1 * this.hpX1 + b2 * this.hpX2 - a1 * this.hpY1 - a2 * this.hpY2;
      this.hpX2 = this.hpX1;
      this.hpX1 = x;
      this.hpY2 = this.hpY1;
      this.hpY1 = y;

      if (bypass) {
        this._emitMicSample(y, playing);
        continue;
      }
      this.ring[this.ringPos] = y;
      this.ringPos = (this.ringPos + 1) % this.histLen;
      this.phaseNum -= this.stepDen;
      while (this.phaseNum <= 0) {
        const frac = (-this.phaseNum) / this.stepDen;
        const out = this._evalSincAt(frac);
        this._emitMicSample(out, playing);
        this.phaseNum += this.stepNum;
      }
    }
  }

  process(inputs, outputs) {
    const outChan = outputs && outputs[0] && outputs[0][0];
    const playing = outChan ? this._fillOutput(outChan) : false;
    const inGroup = inputs && inputs[0];
    this._pushMicBlock(inGroup, playing);
    return true;
  }
}

registerProcessor("jarvis-voice-worklet", JarvisVoiceWorklet);
