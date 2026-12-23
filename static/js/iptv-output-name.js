/* How a category built on a channel collection is named (DESIGN-collections.md D12,
   dev/changelog/2262): the same as its collection, following a rename of it, or a name of its
   own. One field, not two choices: how it is named and the name itself on one line, the name
   greyed while it follows. New category and both Rename dialogs draw it from here. */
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

  window.outputCategoryName = { field, wire };
}());
