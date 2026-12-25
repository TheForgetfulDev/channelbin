/* How a category built on a channel collection is named (DESIGN-collections.md D12,
   dev/changelog/2262): the same as its collection, following a rename of it, or a name of its
   own. One field, not two choices: how it is named and the name itself on one line, the name
   greyed while it follows. New category draws the field from here, and both pages' Rename dialog is ask(). */
(function () {
  'use strict';

  // `o`: { id, name (the category's own name, '' for none yet), follows, collection (the
  // collection's name, which the box shows while it follows), max }.
  function field(o) {
    const shown = o.follows ? o.collection : o.name;
    return `<div class="name-how" data-name-how="${escHtml(o.id)}" data-collection="${escHtml(o.collection || '')}" data-own="${escHtml(o.name || '')}">
      <select class="form-control" id="${escHtml(o.id)}-mode" aria-label="How the category is named">
        <option value="match"${o.follows ? ' selected' : ''}>The same as its channel collection</option>
        <option value="own"${o.follows ? '' : ' selected'}>A name of its own</option>
      </select>
      <input class="form-control" id="${escHtml(o.id)}-name" maxlength="${Number(o.max) || 100}" value="${escHtml(shown || '')}" aria-label="Category name on the IPTV output"${o.follows ? ' disabled' : ''}>
    </div>`;
  }

  // Wire one drawn field inside `root`: choosing a way greys or frees the name. `setCollection`
  // on the returned object changes which collection's name the greyed box shows.
  function wire(root, id) {
    const wrap = root.querySelector(`[data-name-how="${id}"]`);
    const mode = root.querySelector(`#${id}-mode`);
    const name = root.querySelector(`#${id}-name`);
    const sync = () => {
      const follows = mode.value === 'match';
      if (!follows && name.disabled) name.value = wrap.dataset.own || wrap.dataset.collection || '';
      if (follows) { if (!name.disabled) wrap.dataset.own = name.value; name.value = wrap.dataset.collection || ''; }
      name.disabled = follows;
      if (!follows) name.select();
    };
    mode.addEventListener('change', sync);
    return {
      setCollection(text) { wrap.dataset.collection = text || ''; if (mode.value === 'match') name.value = text || ''; },
      // { follows: true } or { follows: false, name }.
      read() { return mode.value === 'match' ? { follows: true } : { follows: false, name: name.value.trim() }; },
      only(way) { mode.value = way; mode.disabled = true; sync(); },
      free() { mode.disabled = false; },
    };
  }

  // The Rename dialog of a category built on a channel collection, for everyone: how it is
  // named and the name on one line. `o`: field()'s { id, name, follows, collection, max } with
  // `current` (the name in the title) and `save(body, said)`, the page's own post-and-refresh,
  // which answers true when it worked.
  function ask(o) {
    const body = `<p class="card-note">The name every IPTV player shows for this category. The same as its channel collection, it follows a rename of the collection; a name of its own stays as you typed it.</p>
${field({ id: o.id, name: o.follows ? '' : o.current, follows: o.follows, collection: o.collection, max: o.max })}`;
    const modal = buildModal({ title: `Rename ${o.current}`, body, footer: [
      { label: 'Cancel', class: 'btn' },
      { label: 'Save', class: 'btn btn-primary', onClick: (close) => {
        const named = naming.read();
        if (!named.follows && !named.name) { showToast('Type a name.', { type: 'error' }); return false; }
        o.save(named.follows ? { follows: true } : { name: named.name },
          (done) => (named.follows ? `Players are sent it as ${done.name}, the name of its channel collection.` : `Players are sent it as ${done.name}.`))
          .then((ok) => { if (ok) close(); });
        return false;
      } },
    ] });
    const naming = wire(modal, o.id);
  }

  window.outputCategoryName = { field, wire, ask };
}());
