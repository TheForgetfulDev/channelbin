// The AI MCP page (templates/ai_mcp.html, mockup 70, dev/changelog/1815). The server renders
// every region; after an action this swaps #ai-chip, #ai-state, #ai-settings, #ai-reads and #ai-history for
// its new render, so the template stays the one renderer. The one thing only this script holds is a
// key just generated: it is in the answer to the POST and nowhere else, so it is shown here
// and written into the connect details until the page is left.
(() => {
  const SWAPPED = ['#ai-chip', '#ai-state', '#ai-settings', '#ai-reads', '#ai-history', '#ai-stats'];
  let newKey = null;

  const state = () => document.getElementById('ai-state').dataset;

  function placeholder() {
    return document.getElementById('ai-connect').dataset.placeholder;
  }

  // Every connect detail that carries the placeholder gets the key. The originals are kept,
  // so a second new key replaces the first rather than finding nothing to replace.
  function fillKey() {
    const slot = placeholder();
    document.querySelectorAll('#ai-connect [data-keyed]').forEach((el) => {
      if (el.dataset.original === undefined) el.dataset.original = el.textContent;
      el.textContent = newKey ? el.dataset.original.split(slot).join(newKey) : el.dataset.original;
    });
    const note = document.querySelector('#ai-connect [data-key-note]');
    if (note) {
      if (note.dataset.original === undefined) note.dataset.original = note.textContent;
      note.textContent = newKey ? 'Your new key is filled in. Treat anything you copy from here like a password.'
        : note.dataset.original;
    }
  }

  // The key is shown above the tabs, in #ai-state, so it is seen whichever tab the person
  // generated it from.
  function showKey() {
    const zone = document.getElementById('ai-state');
    zone.querySelector('.ai-key-once')?.remove();
    const box = document.createElement('div');
    box.className = 'notice notice-info ai-key-once';
    box.innerHTML = `<div><strong>Here is your key. Copy it now: ChannelBin shows it only this once.</strong> It keeps a scrambled copy that can check a key but cannot show it again. Until you leave this page it is filled into the details on Connect an app.
      <div class="of-conn"><span class="k">Key</span><span class="v" data-copy-value>${escHtml(newKey)}</span>
      <span class="a"><button class="btn btn-sm" data-act="copy" data-label="Key">${icon('copy')}Copy</button></span></div></div>`;
    zone.prepend(box);
  }

  async function refresh() {
    await swapFromServer(SWAPPED);
    if (newKey) showKey();
  }

  async function generate() {
    if (state().hasKey) {
      const ok = await confirmModal({
        title: 'Generate a new key',
        message: 'ChannelBin generates a new key and shows it once.',
        consequence: 'The old key stops working at once. Every AI app using it needs the new one.',
        confirmLabel: 'Generate a new key',
      });
      if (!ok) return;
    }
    const res = await jsonFetch('/api/ai-mcp/key', { method: 'POST' });
    newKey = res.key;
    try {
      await refresh();
    } catch (e) {
      // The old key is already dead and this one is shown only here: a failed redraw of the
      // page must not lose it.
      showKey();
    }
    fillKey();
    showToast(res.replaced ? 'A new key is generated, and the old one no longer works. Copy the new one now.'
      : 'Your key is generated. Copy it now.');
  }

  async function deleteKey() {
    const ok = await confirmModal({
      title: 'Delete the key',
      message: 'Every AI app using it stops getting answers at once, and AI MCP is turned off.',
      consequence: 'To connect one again, generate a new key.',
      confirmLabel: 'Delete key',
      danger: true,
    });
    if (!ok) return;
    await jsonFetch('/api/ai-mcp/key', { method: 'DELETE' });
    newKey = null;
    await refresh();
    fillKey();
    showToast('The key is deleted and AI MCP is turned off.');
  }

  async function power(on) {
    if (!on) {
      const ok = await confirmModal({
        title: 'Turn off AI MCP',
        message: 'Every AI app stops getting answers at once.',
        consequence: state().loaded
          ? `The memory it used comes back the next time ChannelBin restarts.` : '',
        confirmLabel: 'Turn off',
      });
      if (!ok) return;
    }
    await jsonFetch('/api/ai-mcp/power', { method: 'POST', body: JSON.stringify({ on }) });
    await refresh();
    showToast(on ? 'AI MCP is on. An AI app with your key can connect now; no restart needed.' : 'AI MCP is off.');
  }

  async function changes(on) {
    if (on) {
      const ok = await confirmModal({
        title: 'Let AI apps make changes',
        message: 'An AI app with your key can then make, change and delete channel collections.',
        consequence: 'Most AI apps ask you before each change, but that is up to the AI app. The History lists every change made.',
        confirmLabel: 'Allow changes',
      });
      if (!ok) return;
    }
    await jsonFetch('/api/ai-mcp/changes', { method: 'POST', body: JSON.stringify({ on }) });
    await refresh();
    showToast(on ? 'AI apps may make changes. One that is already connected may need to reconnect to see them.'
      : 'AI apps can only read now.');
  }

  async function change(tool, on) {
    await jsonFetch('/api/ai-mcp/changes', { method: 'POST', body: JSON.stringify({ tool, on }) });
    await refresh();
  }

  function pickApp(id) {
    document.querySelectorAll('#ai-connect [data-act="app"]').forEach((t) => {
      const on = t.dataset.app === id;
      t.classList.toggle('active', on);
      t.setAttribute('aria-selected', String(on));
    });
    document.querySelectorAll('#ai-connect [data-pane]').forEach((p) => { p.hidden = p.dataset.pane !== id; });
  }

  async function copy(el) {
    const holder = el.closest('.of-conn, .code-snip');
    const v = holder && holder.querySelector('[data-copy-value]');
    const text = v ? v.textContent : '';
    try {
      await copyText(text);
    } catch (err) {
      showToast(err.message, { type: 'error' });
      return;
    }
    showToast(`${el.dataset.label} copied.${text.includes(placeholder()) ? ` Put your key in place of ${placeholder()}.` : ''}`);
  }

  document.addEventListener('click', async (e) => {
    const el = e.target.closest('#ai-state [data-act], #ai-connect [data-act], #ai-settings [data-act]');
    if (!el) return;
    e.preventDefault();
    const act = el.dataset.act;
    try {
      if (act === 'key-generate') await generate();
      else if (act === 'key-delete') await deleteKey();
      else if (act === 'power') await power(el.dataset.to === 'on');
      else if (act === 'changes') await changes(el.dataset.to === 'on');
      else if (act === 'change') await change(el.dataset.tool, el.dataset.to === 'on');
      else if (act === 'app') pickApp(el.dataset.app);
      else if (act === 'copy') await copy(el);
    } catch (err) {
      showToast(err.message, { type: 'error' });
    }
  });

  const strip = document.getElementById('ai-tabs');
  // The On chip (data-tab-go) chooses Settings in place.
  initTabs(strip, {
    param: 'tab',
    goLinks: true,
    onSelect: (id) => {
      document.querySelectorAll('[data-tab-panel]').forEach((p) => { p.hidden = p.dataset.tabPanel !== id; });
    },
  });
  bindHistoryChips('#ai-history');
})();
