"""The Jobs tab's card as a browser draws it (tests/support/jobs_render.mjs).

The table's rows are drawn by static/js/jobs.js from the page's boot list
(dev/changelog/2139), so a test that reads what a job's row says renders the page through
this rather than reading the server's HTML.
"""
import json
import os
import shutil
import subprocess
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
HARNESS = os.path.join(REPO, 'tests', 'support', 'jobs_render.mjs')


def available():
    return shutil.which('node') is not None and os.path.isdir(os.path.join(REPO, 'node_modules', 'jsdom'))


def jobs_card(page_html, phone=False):
    """The #jb-card markup after jobs.js drew it. Raises when the script reported an error."""
    with tempfile.TemporaryDirectory(prefix='jobs_render_') as tmp:
        path = os.path.join(tmp, 'page.html')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(page_html)
        argv = [shutil.which('node'), HARNESS, path, REPO] + (['phone'] if phone else [])
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=120, cwd=REPO)
    if proc.returncode != 0:
        raise AssertionError(f'jobs_render failed:\n{proc.stderr[-4000:]}')
    out = json.loads(proc.stdout)
    if out['errors']:
        raise AssertionError(f'jobs.js reported errors: {out["errors"]}')
    return out['card']
