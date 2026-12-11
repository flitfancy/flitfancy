/* Incremental SHA-256: bounded memory when checking large browser Files. */
(function (global) {
  "use strict";
  const chunk = 1024 * 1024;
  const workerUrl = typeof document === "undefined" ? null : document.currentScript?.src;
  const K = new Uint32Array([
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2,
  ]);
  const rotate = (x, n) => (x >>> n) | (x << (32 - n));
  function createHasher() {
    const state = new Uint32Array([0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19]);
    const words = new Uint32Array(64), tail = new Uint8Array(64);
    let used = 0, size = 0;
    function block(bytes, offset) {
      for (let i = 0; i < 16; i++) {
        const j = offset + i * 4;
        words[i] = (bytes[j] << 24) | (bytes[j+1] << 16) | (bytes[j+2] << 8) | bytes[j+3];
      }
      for (let i = 16; i < 64; i++) {
        const x = words[i-15], y = words[i-2];
        words[i] = words[i-16] + (rotate(x,7)^rotate(x,18)^(x>>>3)) + words[i-7] + (rotate(y,17)^rotate(y,19)^(y>>>10));
      }
      // Each 64-byte block touches this state. Keep it in scalar variables.
      let a = state[0], b = state[1], c = state[2], d = state[3];
      let e = state[4], f = state[5], g = state[6], h = state[7];
      for (let i = 0; i < 64; i++) {
        const t1 = (h + (rotate(e,6)^rotate(e,11)^rotate(e,25)) + ((e&f)^(~e&g)) + K[i] + words[i]) | 0;
        const t2 = ((rotate(a,2)^rotate(a,13)^rotate(a,22)) + ((a&b)^(a&c)^(b&c))) | 0;
        h=g; g=f; f=e; e=(d+t1)|0; d=c; c=b; b=a; a=(t1+t2)|0;
      }
      state[0] += a;
      state[1] += b;
      state[2] += c;
      state[3] += d;
      state[4] += e;
      state[5] += f;
      state[6] += g;
      state[7] += h;
    }
    return {
      update(bytes) {
        size += bytes.length;
        let offset = 0;
        if (used) {
          const take = Math.min(64-used, bytes.length);
          tail.set(bytes.subarray(0,take),used); used += take; offset += take;
          if (used === 64) { block(tail,0); used=0; }
        }
        while (offset+64 <= bytes.length) { block(bytes,offset); offset+=64; }
        if (offset < bytes.length) { tail.set(bytes.subarray(offset),0); used=bytes.length-offset; }
      },
      hex() {
        const final = new Uint8Array(used < 56 ? 64 : 128);
        final.set(tail.subarray(0,used)); final[used]=0x80;
        const view = new DataView(final.buffer);
        view.setUint32(final.length-8, Math.floor(size / 0x20000000));
        view.setUint32(final.length-4, (size*8) >>> 0);
        for (let i=0;i<final.length;i+=64) block(final,i);
        return Array.from(state, value => value.toString(16).padStart(8,"0")).join("");
      },
    };
  }
  async function hashSlices(file, onProgress, cancelled) {
    const hasher = createHasher();
    for (let offset=0;offset<file.size;offset+=chunk) {
      if (cancelled()) throw new Error("已暂停文件准备");
      const bytes = new Uint8Array(await file.slice(offset,offset+chunk).arrayBuffer());
      if (cancelled()) throw new Error("已暂停文件准备");
      hasher.update(bytes); onProgress(Math.min(file.size,offset+chunk));
      // Blob reads already yield; timers throttle uploads in background tabs.
    }
    return hasher.hex();
  }

  function hashInWorker(file, onProgress, cancelled, signal) {
    let worker;
    try {
      worker = new global.Worker(workerUrl);
    } catch (_) {
      return Promise.resolve(null);
    }
    return new Promise((resolve, reject) => {
      function finish(digest, error) {
        signal?.removeEventListener("abort", abort);
        worker.terminate();
        if (error) reject(error);
        else resolve(digest);
      }
      const abort = () => finish(null, new Error("已暂停文件准备"));
      worker.onmessage = ({data}) => {
        if (cancelled()) abort();
        else if (data.error) finish(null, new Error(data.error));
        else if (data.digest) finish(data.digest);
        else onProgress(data.bytes);
      };
      worker.onerror = event => {
        event.preventDefault();
        finish(null);
      };
      worker.onmessageerror = () => finish(null);
      if (cancelled()) { abort(); return; }
      signal?.addEventListener("abort", abort, {once: true});
      try {
        worker.postMessage(file);
      } catch (_) {
        finish(null);
      }
    });
  }

  async function fileHash(file, onProgress, cancelled, signal) {
    const isCancelled = () => signal?.aborted || cancelled();
    if (workerUrl && typeof global.Worker === "function" && file.size >= 4 * chunk) {
      const digest = await hashInWorker(file, onProgress, isCancelled, signal);
      if (digest) return digest;
    }
    return hashSlices(file, onProgress, isCancelled);
  }

  if (typeof window === "undefined") {
    global.onmessage = async ({data:file}) => {
      try {
        const digest = await hashSlices(file, bytes => global.postMessage({bytes}), () => false);
        global.postMessage({digest});
      } catch (error) {
        global.postMessage({error: error?.message || "无法读取文件"});
      }
    };
  } else {
    global.FlitFancyBridgeHash = { createHasher, fileHash };
  }
})(typeof window === "undefined" ? self : window);
