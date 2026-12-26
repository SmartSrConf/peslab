// ---- Playback engine: stem mix + WSOLA time-stretch + resampling pitch shift + click ----
class Engine {
  constructor(sr) {
    this.sr = sr; this.d = null; this.len = 0; this.playing = false; this.pos = 0;
    this.tempo = 1; this.pr = 1; this.g = { master: 1, s: [] };
    this.loop = { on: false, a: 0, b: 0 }; this.beats = null; this.phase = 0; this.click = false; this.clickVol = 0.5; this.countIn = false;
    const N = 2048; this.N = N; this.Hs = N / 2;
    this.win = new Float32Array(N); for (let i = 0; i < N; i++) this.win[i] = 0.5 - 0.5 * Math.cos(2 * Math.PI * i / N);
    this.aL = new Float32Array(N); this.aR = new Float32Array(N);
    this.fs = 1 << 15; this.fm = this.fs - 1; this.fL = new Float32Array(this.fs); this.fR = new Float32Array(this.fs);
    this.tg = new Float32Array(512); this.rg = new Float32Array(512);
    this.mode = -1; this.ev = []; this.rep = 0; this.bi = 0; this.ck = 0; this.ckN = 1; this.ckF = 1000; this.ckP = 0;
    this.ci = 0; this.ciCtr = 0; this.l = 0; this.r = 0;
  }
  load(d) { this.d = d; this.len = d.oL.length; this.pos = 0; this.playing = false; this.mode = -1; }
  setStems(s) { this.d.st = s; }
  set(p) {
    for (const k in p) {
      if (k === 'g') this.g = p.g;
      else if (k === 'loop') { Object.assign(this.loop, p.loop); if (this.loop.on && (this.pos >= this.loop.b || this.pos < this.loop.a)) this.seek(this.loop.a); }
      else if (k === 'beats') { this.beats = p.beats; this.findBeat(); }
      else this[k] = p[k];
    }
  }
  findBeat() { const b = this.beats; if (!b) return; let lo = 0, hi = b.length; while (lo < hi) { const m = (lo + hi) >> 1; if (b[m] < this.pos) lo = m + 1; else hi = m; } this.bi = lo; }
  seek(p) { this.pos = Math.max(0, Math.min(this.len - 1, p)); this.mode = -1; this.findBeat(); this.ev.push({ t: 'pos', pos: this.pos }); }
  play() {
    if (this.pos >= this.len - 1) this.seek(this.loop.on ? this.loop.a : 0);
    this.playing = true; this.mode = -1;
    if (this.countIn && this.bpm) { this.ci = 4; this.ciCtr = 0; }
  }
  pause() { this.playing = false; this.ci = 0; this.ev.push({ t: 'pos', pos: this.pos }); }
  rd(i) {
    if (i < 0 || i >= this.len) { this.l = 0; this.r = 0; return; }
    const d = this.d, g = this.g, S = g.master / 32768, st = d.st;
    if (st && st.length) {
      let l = 0, r = 0; const gs = g.s;
      for (let j = 0; j < st.length; j++) { const w = gs[j] === undefined ? 1 : gs[j]; if (w) { l += w * st[j].L[i]; r += w * st[j].R[i]; } }
      this.l = l * S; this.r = r * S;
    } else { this.l = d.oL[i] * S; this.r = d.oR[i] * S; }
  }
  mono(i) { this.rd(i); return this.l + this.r; }
  resetStretch() { this.aL.fill(0); this.aR.fill(0); this.W = 0; this.RP = 0; this.ap = this.pos; this.prev = -1; }
  search(nom) {
    const Hs = this.Hs, D = 512, tg = this.tg, rg = this.rg, base = this.prev + Hs, rs = nom - D;
    for (let j = 0; j < 256; j++) tg[j] = this.mono(base + 4 * j);
    for (let j = 0; j < 512; j++) rg[j] = this.mono(rs + 4 * j);
    let e = 0; for (let j = 0; j < 256; j++) e += rg[j] * rg[j];
    let bo = 0, bv = -1e9;
    for (let o = 0; o <= 256; o++) {
      let c = 0; for (let j = 0; j < 256; j++) c += tg[j] * rg[o + j];
      const v = c / Math.sqrt(e + 1e-9); if (v > bv) { bv = v; bo = o; }
      if (o < 256) { e += rg[o + 256] * rg[o + 256] - rg[o] * rg[o]; if (e < 0) e = 0; }
    }
    const coarse = rs + 4 * bo; let best = coarse; bv = -1e9;
    for (let j = 0; j < 256; j++) tg[j] = this.mono(base + 4 * j);
    for (let dlt = -3; dlt <= 3; dlt++) {
      let c = 0, en = 0; for (let j = 0; j < 256; j++) { const x = this.mono(coarse + dlt + 4 * j); c += tg[j] * x; en += x * x; }
      const v = c / Math.sqrt(en + 1e-9); if (v > bv) { bv = v; best = coarse + dlt; }
    }
    return Math.max(0, best);
  }
  gen() {
    const N = this.N, Hs = this.Hs, Ha = Hs * this.tempo / this.pr, lp = this.loop;
    if (lp.on && lp.b - lp.a > 2 * N && this.ap + N > lp.b) this.ap -= (lp.b - lp.a);
    const nom = Math.round(this.ap), act = this.prev < 0 ? nom : this.search(nom);
    const w = this.win, aL = this.aL, aR = this.aR;
    for (let i = 0; i < N; i++) { this.rd(act + i); aL[i] += this.l * w[i]; aR[i] += this.r * w[i]; }
    const m = this.fm; for (let i = 0; i < Hs; i++) { this.fL[(this.W + i) & m] = aL[i]; this.fR[(this.W + i) & m] = aR[i]; }
    this.W += Hs; aL.copyWithin(0, Hs); aL.fill(0, N - Hs); aR.copyWithin(0, Hs); aR.fill(0, N - Hs);
    this.prev = act; this.ap += Ha;
  }
  tick(down) { this.ckN = Math.round(0.035 * this.sr); this.ck = this.ckN; this.ckF = down ? 1760 : 1175; this.ckP = 0; }
  process(outL, outR, n) {
    if (!this.d) { outL.fill(0); if (outR !== outL) outR.fill(0); return; }
    const str = Math.abs(this.tempo - 1) > 1e-3 || Math.abs(this.pr - 1) > 1e-4;
    if (this.playing && this.mode !== (str ? 1 : 0)) { this.mode = str ? 1 : 0; if (str) this.resetStretch(); }
    const m = this.fm, lp = this.loop, beats = this.beats;
    for (let k = 0; k < n; k++) {
      let L = 0, R = 0;
      if (this.playing && this.ci > 0) {
        if (this.ciCtr <= 0) { this.tick(this.ci === 4); this.ci--; this.ciCtr = Math.round(60 / this.bpm / this.tempo * this.sr); }
        this.ciCtr--;
      } else if (this.playing && this.ci === 0 && this.ciCtr > 0) {
        this.ciCtr--;
      } else if (this.playing) {
        if (this.mode === 0) { this.rd(Math.floor(this.pos)); L = this.l; R = this.r; this.pos += 1; }
        else {
          const i = Math.floor(this.RP); while (this.W <= i + 2) this.gen();
          const f = this.RP - i, fL = this.fL, fR = this.fR;
          const a0 = i > 0 ? fL[(i - 1) & m] : 0, a1 = fL[i & m], a2 = fL[(i + 1) & m], a3 = fL[(i + 2) & m];
          const b0 = i > 0 ? fR[(i - 1) & m] : 0, b1 = fR[i & m], b2 = fR[(i + 1) & m], b3 = fR[(i + 2) & m];
          L = ((((0.5 * (a3 - a0) + 1.5 * (a1 - a2)) * f + (a0 - 2.5 * a1 + 2 * a2 - 0.5 * a3)) * f + 0.5 * (a2 - a0)) * f + a1);
          R = ((((0.5 * (b3 - b0) + 1.5 * (b1 - b2)) * f + (b0 - 2.5 * b1 + 2 * b2 - 0.5 * b3)) * f + 0.5 * (b2 - b0)) * f + b1);
          this.RP += this.pr; this.pos += this.tempo;
        }
        if (lp.on && this.pos >= lp.b) { this.pos -= (lp.b - lp.a); if (this.mode === 0) this.pos = lp.a; this.rep++; this.findBeat(); this.ev.push({ t: 'loop', n: this.rep }); }
        if (this.pos >= this.len) { this.playing = false; this.pos = this.len - 1; this.ev.push({ t: 'end' }); }
        if (this.click && beats) { while (this.bi < beats.length && beats[this.bi] <= this.pos) { this.tick(((this.bi - this.phase) % 4 + 4) % 4 === 0); this.bi++; } }
      }
      if (this.ck > 0) {
        const e = this.ck / this.ckN, s = Math.sin(this.ckP) * e * e * this.clickVol;
        this.ckP += 2 * Math.PI * this.ckF / this.sr; this.ck--; L += s; R += s;
      }
      outL[k] = L; outR[k] = R;
    }
    if (this.playing) { this.cnt = (this.cnt || 0) + n; if (this.cnt >= 2048) { this.cnt = 0; this.ev.push({ t: 'pos', pos: this.pos }); } }
  }
}
function hostMsg(e, m) {
  if (m.t === 'load') e.load(m.d); else if (m.t === 'stems') e.setStems(m.d); else if (m.t === 'set') e.set(m.p);
  else if (m.t === 'seek') e.seek(m.pos); else if (m.t === 'play') e.play(); else if (m.t === 'pause') e.pause();
}

class PesLabProc extends AudioWorkletProcessor {
  constructor() { super(); this.e = new Engine(sampleRate); this.port.onmessage = m => hostMsg(this.e, m.data); }
  process(i, o) { const out = o[0]; this.e.process(out[0], out[1] || out[0], out[0].length); if (this.e.ev.length) { this.port.postMessage(this.e.ev); this.e.ev = []; } return true; }
}
registerProcessor('peslab', PesLabProc);
