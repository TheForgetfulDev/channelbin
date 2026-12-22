// The theme dialog (design/standard.md 4, the Theme parts; dev/changelog/2011): opened by the
// theme button at the sidebar's foot, Theme in More's foot and the Theme row in Settings. Every color in it comes from
// the server: the map from a scheme to the tokens is app/themes.py's alone, so picking asks
// /api/theme/preview for the page's CSS and every card's picture rather than working them out
// here. Picking previews on the page; Save keeps it, Cancel puts the saved theme back.
(() => {
  'use strict';
  const styleEl = () => document.getElementById('theme-css');
  const deviceWord = () => (deviceIsLight() ? 'light' : 'dark');

  const ACCENTS = [['#3b82f6', 'Blue'], ['#6366f1', 'Indigo'], ['#8b5cf6', 'Violet'], ['#ec4899', 'Pink'],
    ['#ef4444', 'Red'], ['#f97316', 'Orange'], ['#22c55e', 'Green'], ['#14b8a6', 'Teal']];
  const OWN_ROWS = [['page', 'Page', 'Behind everything'], ['card', 'Cards', 'A card, a dialog, the lists'],
    ['text', 'Text', 'Words, and the lighter words worked out from them'],
    ['accent', 'Accent', 'Buttons, links, the chosen tab'], ['ok', 'Good', 'Done, works'],
    ['warn', 'Needs attention', 'Waiting, trouble'], ['bad', 'Failed', 'Broken, recording now, delete']];

  let dlg = null;

  // A theme's small picture: the page, the sidebar, a card with two lines of text and four
  // chips. The one place a literal color is written: it is the theme the card shows.
  function layer(p, cls) {
    const c = (k) => escHtml(p[k] || '');
    return `<span class="th-layer${cls ? ` ${cls}` : ''}" style="background:${c('bg0')}">`
      + `<span class="th-pside" style="background:${c('bg-side')}"></span>`
      + `<span class="th-pcard" style="background:${c('bg1')};border-color:${c('border-soft')}">`
      + `<b style="background:${c('text')}"></b><b style="background:${c('text-muted')}"></b>`
      + `<span class="th-pchips"><i style="background:${c('accent-solid')}"></i><i style="background:${c('ok-solid')}"></i>`
      + `<i style="background:${c('warn-solid')}"></i><i style="background:${c('bad-solid')}"></i></span></span></span>`;
  }

  function card(t) {
    const on = t.id === dlg.draft.theme;
    let pic;
    let meta;
    if (t.kind === 'system') {
      pic = layer(t.picture) + layer(t.picture_light, 'th-lit');
      meta = `As your device is set: ${deviceWord()} now`;
    } else {
      pic = layer(t.picture);
      meta = `${t.kind === 'dark' ? 'Dark' : 'Light'} · ${escHtml(t.by)}`;
    }
    const tip = t.author ? ` data-tip="${escHtml(`${t.name}, by ${t.author}`)}"` : '';
    return `<button type="button" class="th-card${on ? ' on' : ''}" data-theme-pick="${escHtml(t.id)}" aria-pressed="${on}"${tip}>`
      + `<span class="th-prev">${pic}</span>`
      + `<span class="th-name"><span>${escHtml(t.name)}</span>${on ? icon('ok', 'th-on') : ''}</span>`
      + `<span class="th-meta">${meta}</span></button>`;
  }

  function bodyHtml() {
    const { cat, draft } = dlg;
    const by = (f) => cat.themes.filter(f);
    const grid = (list, cls) => `<div class="th-grid${cls ? ` ${cls}` : ''}">${list.map(card).join('')}</div>`;
    const top = by((t) => ['system', 'channelbin-dark', 'channelbin-light'].includes(t.id));
    const more = by((t) => !top.includes(t) && !t.yours);
    const mine = by((t) => t.yours);
    const custom = draft.accent && !ACCENTS.some(([c]) => c === draft.accent);
    const accent = '<div><h3>Accent</h3><p class="page-intro">Buttons, links, the chosen tab and switches. '
      + 'Good, failed and the rest keep the theme\'s colors.</p><div class="swatch-row">'
      + `<button type="button" class="swatch${!draft.accent ? ' on' : ''}" data-theme-accent="">The theme's own</button>`
      + ACCENTS.map(([c, l]) => `<button type="button" class="swatch swatch-dot${draft.accent === c ? ' on' : ''}" data-theme-accent="${c}"`
        + ` aria-label="${l}" data-tip="${l}"><i style="background:${c}"></i></button>`).join('')
      + `<label class="swatch swatch-any${custom ? ' on' : ''}"><span>Any color</span>`
      + `<input type="color" data-theme-accent-any value="${escHtml(draft.accent || cat.own_from.colors.accent)}"></label></div></div>`;
    const own = '<div><h3>Your own colors</h3><p class="page-intro">Seven colors. Everything else (the bands, '
      + 'tints, chips and borders) is worked out from them. Change one and the pages show the theme called Your own, under Yours.</p>'
      + `<div class="th-own">${OWN_ROWS.map(([k, l, d]) => settingRow({
        label: l, desc: escHtml(d),
        control: `<input type="color" data-theme-own="${k}" value="${escHtml(draft.own[k])}" aria-label="${l}">`,
      })).join('')}</div>`
      + `<div class="th-own-acts"><button type="button" class="btn btn-sm" data-theme-own-from>Start from ${escHtml(cat.own_from.name)}</button></div></div>`;
    return '<div class="th-dlg"><div>'
      + '<p class="page-intro">System follows your device: ChannelBin Dark while it is set to dark, ChannelBin Light while it is set '
      + 'to light. Every other theme looks the same whatever the device says.</p>'
      + grid(top, 'th-top')
      + `<h4 class="sec-head">More themes <span class="cnt">${more.length}</span></h4>${grid(more)}`
      + `<h4 class="sec-head">Yours <span class="cnt">${mine.length}</span></h4>${grid(mine)}</div>`
      + accent + own
      + `<details class="th-add"${dlg.addOpen ? ' open' : ''}><summary>Add a base16 scheme</summary>`
      + '<p class="page-intro">Paste a base16 scheme\'s YAML to add any theme you want.</p>'
      + `<textarea class="form-control" rows="6" data-theme-yaml placeholder="name: &quot;My scheme&quot;&#10;palette:&#10;  base00: &quot;#1d1f21&quot;&#10;  ...">${escHtml(dlg.yaml)}</textarea>`
      + `<div class="th-add-row"><button type="button" class="btn" data-theme-add>Add</button>`
      + `<span class="th-add-msg${dlg.addErr ? ' err' : ''}">${escHtml(dlg.addMsg)}</span></div></details></div>`;
  }

  function render() {
    if (!dlg) return;
    const body = dlg.overlay.querySelector('.modal-body');
    const top = body.scrollTop;
    const ta = body.querySelector('[data-theme-yaml]');
    if (ta) dlg.yaml = ta.value;
    const det = body.querySelector('.th-add');
    if (det) dlg.addOpen = det.open;
    body.innerHTML = bodyHtml();
    body.scrollTop = top;
  }

  // The draft's CSS and pictures, from the server. Only the newest answer is drawn, so a slow
  // one cannot put back a pick made after it.
  async function preview({ redraw = true } = {}) {
    const mine = dlg;
    if (!mine) return;
    const seq = ++mine.seq;
    try {
      const res = await jsonFetch('/api/theme/preview', { method: 'POST', body: JSON.stringify({ choice: mine.draft }) });
      if (mine !== dlg || seq !== mine.seq) return;
      mine.cat = res;
      styleEl().textContent = res.css;
      if (redraw) render();
    } catch (e) {
      if (mine === dlg) showToast(`The preview could not be drawn: ${e.message}`, { type: 'error' });
    }
  }

  function markOn(id) {
    dlg.overlay.querySelectorAll('.th-card').forEach((c) => {
      const on = c.dataset.themePick === id;
      c.classList.toggle('on', on);
      c.setAttribute('aria-pressed', on);
    });
  }

  async function addScheme() {
    const mine = dlg;
    const ta = mine.overlay.querySelector('[data-theme-yaml]');
    mine.yaml = ta ? ta.value : '';
    if (mine.draft.schemes.length >= mine.cat.max_schemes) {
      Object.assign(mine, { addErr: true, addMsg: `You have ${mine.cat.max_schemes} schemes of your own, the most ChannelBin keeps.` });
      render();
      return;
    }
    try {
      const res = await jsonFetch('/api/theme/scheme', { method: 'POST', body: JSON.stringify({ yaml: mine.yaml }) });
      if (mine !== dlg) return;
      const used = mine.draft.schemes.map((s) => parseInt(s.id.slice(5), 10));
      const n = (used.length ? Math.max(...used) : 0) + 1;
      const s = { id: `user-${n}`, name: res.scheme.name || `Your scheme ${n}`, author: res.scheme.author, palette: res.scheme.palette };
      mine.draft.schemes.push(s);
      mine.draft.theme = s.id;
      Object.assign(mine, { addErr: false, addMsg: `Added ${s.name}, and picked it.`, yaml: '' });
    } catch (e) {
      if (mine !== dlg) return;
      Object.assign(mine, { addErr: true, addMsg: e.message });
      render();
      return;
    }
    await preview();
  }

  // True from the button's press until the dialog closes, so a second press while the themes
  // load opens nothing.
  let opening = false;

  async function openDialog() {
    if (dlg || opening) return;
    opening = true;
    let cat;
    try {
      cat = await jsonFetch('/api/theme');
    } catch (e) {
      opening = false;
      showToast(`The themes could not be loaded: ${e.message}`, { type: 'error' });
      return;
    }
    const savedCss = styleEl().textContent;
    let saved = false;
    const draft = JSON.parse(JSON.stringify(cat.choice));
    dlg = { cat, draft, seq: 0, yaml: '', addMsg: '', addErr: false, addOpen: false };
    const mine = dlg;
    let timer = null;
    const overlay = buildModal({
      title: 'Theme', tile: ['theme', 'violet'], body: '',
      footer: [{ label: 'Cancel', class: 'btn' }, {
        label: 'Save', class: 'btn btn-primary', onClick: (close) => {
          // The answer may come after the dialog was closed some other way: the saved theme
          // still goes on the page, since it is the one every page now opens in.
          jsonFetch('/api/theme', { method: 'POST', body: JSON.stringify({ choice: mine.draft }) }).then((res) => {
            saved = true;
            styleEl().textContent = res.css;
            const name = (mine.cat.themes.find((t) => t.id === res.choice.theme) || {}).name || 'Your theme';
            if (dlg === mine) close();
            showToast(res.choice.theme === 'system'
              ? 'Theme saved: System. ChannelBin Dark while your device is set to dark, ChannelBin Light while it is set to light.'
              : `Theme saved: ${name}. Every page opens in it from now on.`);
          }).catch((e) => showToast(`The theme could not be saved: ${e.message}`, { type: 'error' }));
          return false;
        },
      }],
      onClose: () => {
        clearTimeout(timer);
        if (!saved) styleEl().textContent = savedCss;
        dlg = null;
        opening = false;
      },
    });
    dlg.overlay = overlay;
    render();

    overlay.addEventListener('click', (e) => {
      const t = e.target.closest('[data-theme-pick],[data-theme-accent],[data-theme-own-from],[data-theme-add]');
      if (!t || !dlg) return;
      const ds = t.dataset;
      if ('themePick' in ds) dlg.draft.theme = ds.themePick;
      else if ('themeAccent' in ds) dlg.draft.accent = ds.themeAccent;
      else if ('themeOwnFrom' in ds) {
        dlg.draft.own = { ...dlg.cat.own_from.colors };
        dlg.draft.theme = 'own';
      } else if ('themeAdd' in ds) { addScheme(); return; }
      preview();
    });
    // While a picker is dragged the dialog is not redrawn (that would drop the picker): the
    // page's colors follow, and the marks move here. The redraw comes with `change`.
    overlay.addEventListener('input', (e) => {
      const t = e.target;
      if (t.matches('[data-theme-accent-any]')) dlg.draft.accent = t.value.toLowerCase();
      else if (t.matches('[data-theme-own]')) {
        dlg.draft.own[t.dataset.themeOwn] = t.value.toLowerCase();
        dlg.draft.theme = 'own';
        markOn('own');
      } else return;
      clearTimeout(timer);
      timer = setTimeout(() => preview({ redraw: false }), 60);
    });
    overlay.addEventListener('change', (e) => {
      if (!e.target.matches('[data-theme-accent-any],[data-theme-own]')) return;
      clearTimeout(timer);
      preview();
    });
  }

  document.addEventListener('click', (e) => {
    const t = e.target.closest('[data-theme-open]');
    if (!t) return;
    e.preventDefault();
    if (typeof closeMenus === 'function') closeMenus();
    const sheet = t.closest('.modal');
    if (sheet && sheet.closeModal) sheet.closeModal();
    openDialog();
  });
})();
