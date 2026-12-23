'use strict';
/**
 * Lightweight V8/OS memory probe for DSH host / headless processes.
 * Enable with: NODE_OPTIONS="--require <path>/host_probe.cjs --expose-gc"
 *              DSH_GUARD_METRICS_FILE="<path>.jsonl"
 * Only processes running the DSH CLI or Desktop host entry write metrics.
 * PTC worker child processes are intentionally ignored.
 * No secrets are read; the output contains only timings and memory figures.
 */
const fs = require('node:fs');
const v8 = require('node:v8');

function isTargetProcess() {
  const args = (process.argv || []).map((x) => String(x).replace(/\\/g, '/'));
  return args.some((x) =>
    x.endsWith('/node_modules/@deepseek-ai/dsh/lib/bin.js') ||
    x.endsWith('/@deepseek-ai/dsh/lib/bin.js') ||
    /\/resources\/app\.asar\/lib\/host\.js$/.test(x)
  );
}

const out = process.env.DSH_GUARD_METRICS_FILE;
if (isTargetProcess() && out) {
  const intervalMs = Math.max(1000, Number(process.env.DSH_GUARD_SAMPLE_MS || 3000));
  const gcEvery = Math.max(1, Number(process.env.DSH_GUARD_GC_SAMPLES || 15));
  let seq = 0;
  const round = (n) => Math.round(Number(n) * 100) / 100;
  const sample = (type, forcedGc) => {
    try {
      const m = process.memoryUsage();
      const h = v8.getHeapStatistics();
      const row = {
        type, t: new Date().toISOString(), pid: process.pid, seq,
        rssMB: round(m.rss / 1048576), heapUsedMB: round(m.heapUsed / 1048576),
        heapTotalMB: round(m.heapTotal / 1048576), externalMB: round(m.external / 1048576),
        arrayBuffersMB: round(m.arrayBuffers / 1048576),
        heapSizeLimitMB: round(h.heap_size_limit / 1048576), forcedGc: forcedGc === true,
      };
      fs.appendFileSync(out, JSON.stringify(row) + '\n');
    } catch {}
  };
  sample('start', false);
  const timer = setInterval(() => {
    seq += 1;
    let didGc = false;
    if (seq % gcEvery === 0 && typeof global.gc === 'function') {
      try { global.gc(); didGc = true; } catch {}
    }
    sample('periodic', didGc);
  }, intervalMs);
  if (typeof timer.unref === 'function') timer.unref();
  process.on('exit', () => { try { clearInterval(timer); sample('exit', false); } catch {} });
}
