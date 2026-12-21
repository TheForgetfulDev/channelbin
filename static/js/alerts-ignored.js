/* The Alerts page's Hidden tab (templates/alerts_ignored.html, dev/changelog/2135). Show them
   again on a row; the list and the tab strip's counts then come back from the server
   (util.js::swapFromServer), so they have one writer and the page never guesses a count. */
(() => {
  'use strict';

  const refresh = () => swapFromServer(['#ig-list', '#al-tabs'])
    .catch((err) => console.warn('Hidden tab refresh failed; a reload shows the list.', err));

  function showAgain(btn) {
    const kind = btn.dataset.act === 'untype';
    const url = kind ? `/api/alerts/kinds/${encodeURIComponent(btn.dataset.arg)}/show`
      : `/api/alerts/ignored/${btn.dataset.arg}/remove`;
    jsonFetch(url, { method: 'POST' })
      .then(() => {
        showToast(kind ? 'That kind of alert will show again, and push where it did.'
          : 'Alerts like that one will show again.');
        refresh();
      })
      .catch((e) => showToast(`Could not show those alerts again: ${e.message}`, { type: 'error' }));
  }

  document.addEventListener('click', (e) => {
    const btn = e.target.closest('#ig-list [data-act="unpattern"], #ig-list [data-act="untype"]');
    if (btn) showAgain(btn);
  });
})();
