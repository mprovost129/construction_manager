/* Receipts acknowledge displayed messages only, never login or notification reads. */
(() => {
  const root = document.querySelector('[data-message-receipts]');
  if (!root) return;
  const csrf = root.querySelector('[name=csrfmiddlewaretoken]')?.value;
  if (!csrf) return;
  const incoming = [...root.querySelectorAll('[data-seen-token]')];
  const outgoing = [...root.querySelectorAll('[data-receipt-message]')];
  const displayed = new Map();
  const confirmed = new Set();
  let busy = false, stopped = false, lastPoll = 0, retryAt = 0, retryDelay = 15000;
  function visible(element) {
    const r = element.getBoundingClientRect();
    const height = Math.min(r.bottom, innerHeight) - Math.max(r.top, 0);
    const width = Math.min(r.right, innerWidth) - Math.max(r.left, 0);
    return height >= Math.min(r.height * 0.5, 150) && width > 0;
  }
  async function tick() {
    if (stopped || document.visibilityState !== 'visible' || !document.hasFocus()) {
      displayed.clear();
      return;
    }
    const now = Date.now();
    const seen = [];
    for (const el of incoming) {
      const token = el.dataset.seenToken;
      if (confirmed.has(token)) continue;
      if (!visible(el)) { displayed.delete(token); continue; }
      if (!displayed.has(token)) displayed.set(token, now);
      if (now - displayed.get(token) >= 1000) seen.push(token);
    }
    if (busy || now < retryAt || (!seen.length && (!outgoing.length || now - lastPoll < 15000))) return;
    const batch = seen.slice(0, 100);
    busy = true;
    lastPoll = now;
    try {
      const response = await fetch(root.dataset.receiptUrl, {
        method: 'POST', credentials: 'same-origin', redirect: 'error',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: JSON.stringify({seen: batch, messages: outgoing.slice(-100).map(el => Number(el.dataset.receiptMessage))})
      });
      if (!response.ok) {
        if ([400, 403, 404].includes(response.status)) stopped = true;
        retryAt = now + retryDelay;
        retryDelay = Math.min(retryDelay * 2, 60000);
        return;
      }
      const data = await response.json();
      retryAt = 0; retryDelay = 15000;
      batch.forEach(token => confirmed.add(token));
      for (const el of outgoing) {
        const status = data.messages[el.dataset.receiptMessage];
        if (!status) continue;
        el.querySelector('[data-receipt-label]').textContent = status.label;
        const list = el.querySelector('[data-receipt-recipients]');
        list.replaceChildren(...(status.recipients.length ? status.recipients : ['No recipient receipt available.']).map(text => {
          const item = document.createElement('li'); item.textContent = text; return item;
        }));
      }
    } catch (_) {
      // Keep the last confirmed state; retry after a delay, never imply success.
      displayed.clear();
      retryAt = now + retryDelay;
      retryDelay = Math.min(retryDelay * 2, 60000);
    } finally { busy = false; }
  }
  const timer = setInterval(tick, 1500);
  addEventListener('pagehide', () => clearInterval(timer), {once: true});
  addEventListener('blur', () => displayed.clear());
  document.addEventListener('visibilitychange', () => displayed.clear());
})();
