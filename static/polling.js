// Self-scheduling refresh: no overlapping requests, with jitter and failure backoff.
export function createPoller({ poll, canPoll, delay, random = Math.random,
  setTimer = setTimeout, clearTimer = clearTimeout }) {
  let active = false, timer = null, running = false, failures = 0;
  function schedule(soon = false) {
    if (!active || timer !== null) return;
    const base = soon ? 1000 : Math.min(300000, delay() * 2 ** Math.min(failures, 4));
    timer = setTimer(tick, base + random() * (soon ? 3000 : base * 0.5));
  }
  async function tick() {
    timer = null;
    if (!active) return;
    if (running || !canPoll()) { schedule(); return; }
    running = true;
    try { await poll(); failures = 0; }
    catch { failures++; }
    finally { running = false; schedule(); }
  }
  return {
    start(soon = false) { active = true; schedule(soon); },
    stop() { active = false; if (timer !== null) clearTimer(timer); timer = null; },
  };
}
