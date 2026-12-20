// The server decides expiry. Another tab may have renewed the same login.
(() => {
  let timer, pending = false, busy = false, idle = true, lastSent = -Infinity;

  function schedule(ms) {
    clearTimeout(timer);
    timer = setTimeout(sync, ms);
  }

  async function sync() {
    if (busy) return;
    busy = true;
    clearTimeout(timer);
    const active = pending;
    pending = false;
    if (active) lastSent = performance.now();
    let delay = 5000;
    try {
      const response = await fetch(active ? '/api/auth/activity' : '/api/auth/me', {
        method: active ? 'POST' : 'GET',
        headers: {'X-Requested-With': 'XMLHttpRequest'},
        cache: 'no-store',
      });
      if (response.status === 401) {
        location.replace('/login');
        return;
      }
      if (response.ok) {
        const {expires_in, timeout_mode} = await response.json();
        idle = timeout_mode !== 'absolute';
        if (Number.isFinite(expires_in)) delay = Math.min(30000, Math.max(250, expires_in * 1000));
      }
    } catch {
      // Recheck after a transient network failure without claiming activity.
    }
    busy = false;
    schedule(pending ? 500 : delay);
  }

  function onInput(event) {
    if (!idle || !event.isTrusted || document.hidden) return;
    if (event.type === 'pointermove' && !event.movementX && !event.movementY) return;
    pending = true;
    // Send the first action immediately, then coalesce bursts of mouse/keyboard input.
    if (!busy) schedule(Math.min(500, Math.max(0, lastSent + 10000 - performance.now())));
  }

  for (const type of ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart', 'input']) {
    document.addEventListener(type, onInput, {capture: true, passive: true});
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden) sync(); });
  window.addEventListener('session-policy-changed', sync);
  window.addEventListener('pageshow', sync);
})();
