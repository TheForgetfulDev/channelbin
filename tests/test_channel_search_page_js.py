"""Tier 0 - the channel search PAGE, driven in a real DOM.

The Browse tab is 2,100 lines of client-side JavaScript over a JSON API, so nothing
between `/api/channels/search` answering correctly and the user seeing the right thing is
reachable from Python. That gap is not theoretical: `templates/channels/search.html`
handed the module its config as a bare top-level `const`, which is a lexical binding and
never a property of `window`, so boot threw on its first line and **not one listener was
registered** - through three whole steps of the build, every one of them verified with
curl and against the JSON endpoints (dev/docs/BUGS.md 2026-07-30 05:15 PM). A dead page and
an empty one look identical from outside, because the server-rendered markup IS the
"nothing active" state.

So this runs the shipped `static/js/util.js` + `static/js/channel-search.js` against the
markup the Flask route really rendered, answering their fetches with what the real
endpoints really returned over a seeded corpus, and asserts on what the page then did.
`tests/support/channel_search_page.mjs` drives it and reports observations; every
assertion lives here, so a failure reads as a sentence about the page rather than as a
node exit code. Same idea as `tests/test_check_modal_js.py`, one level up: that one calls
pure helpers, this one dispatches real events and reads the DOM back.

What this CANNOT cover, so that nobody reads a green run as more than it is: jsdom
computes no layout, so the frozen Channel-column width (`freezeNameCol()`) and every other
geometric question need a browser; and jsdom does not fetch `<script src>`, so the three
shared modals (check-modal.js, group-modal.js, dup-modal.js) are absent here.

The node process runs ONCE for the whole module and every class reads its slice of the
result - booting jsdom five times and waiting out the page's 250ms debounce is the
expensive part, and it is the same page each time.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support import seed  # noqa: E402
from tests.support.search import only_hiding, show_all_query  # noqa: E402
from app import db, duplicate_streams  # noqa: E402
from app.accounts import NORM_DISABLED, NORM_MPEGTS  # noqa: E402
from app.database import EPGEntry, Tag, TagPattern  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOW_ALL = show_all_query()

HARNESS = os.path.join(REPO, 'tests', 'support', 'channel_search_page.mjs')
JSDOM = os.path.join(REPO, 'node_modules', 'jsdom')

# The four fixtures the harness reads, and the request each is the real answer to.
_FIXTURES = {
    'rows.json': '/api/channels/search?facets=',
    # Nothing hidden, so a whole duplicate cluster is present and its members carry the
    # `dup.ids` the drill-in navigates by. SHOW_ALL rather than a bare `standing=`: since
    # the inversion (dev/changelog/778) an empty set hides everything it can.
    'rows_dup.json': '/api/channels/search?facets=&' + SHOW_ALL,
    # One row a page, so the pager really has a Next to click.
    'rows_paged.json': '/api/channels/search?facets=&per_page=1',
    # The AIRING grain, with nothing being hidden so all three seeded showings are
    # present - by default the ended one is hidden, and an ended showing is the state the
    # Record button has to render as disabled.
    #
    # ITS NUMBERS COME FROM THEIR OWN ENDPOINTS, and they have to: with the past in, the row
    # endpoint declines the total and the rail outright, because every aggregate over an
    # airing search that includes ended showings reads the whole table (dev/changelog/681).
    # That is the real answer to this URL, and the harness merges the two below back
    # together so the airing scenarios see the state the page actually settles into -
    # rows, then counts, then the rail. A scenario ABOUT declining passes `declineWhy`
    # instead, rather than depending on a fixture happening to be in that state.
    'rows_airings.json': '/api/channels/search?grain=airings&facets=&' + SHOW_ALL,
    'airings_counts.json': '/api/channels/search/counts?grain=airings&' + SHOW_ALL,
    'airings_facets.json': '/api/channels/search/facets?grain=airings&' + SHOW_ALL,
    # The same with One row per channel on, for the facets the rail leaves out on purpose
    # and the sentence the server gives for it (dev/changelog/1187).
    'airings_facets_firstonly.json': '/api/channels/search/facets?grain=airings&' + '&'.join(
        f'standing={k}' for k in sorted(only_hiding('firstonly'))),
    # Beta has zero channels, so its id is genuinely absent from `facets.acct` (not
    # merely uncounted) - the real, counted 0 that a "Filter by" suggestion must not
    # offer (dev/docs/BUGS.md 2026-08-12, the 0-result suggestion bug).
    'rows_acctfacets.json': '/api/channels/search?facets=acct',
    # The category facet counted, for the folding of a category nothing in the search
    # counts (dev/changelog/1949).
    'rows_catfacets.json': '/api/channels/search?facets=cat',
    'catalog.json': '/api/channels/search/catalog',
}

_RESULT = None


def _seed_corpus():
    """The same shape as tests/test_channel_search_api.py's corpus - a duplicate cluster
    whose winner is decided by the in-guide rung rather than by health, an out-of-guide
    row for the row actions, a tag that matches by pattern, and a group for the action
    context."""
    now = datetime.utcnow()
    acct = seed.make_account(name='Alpha', url_normalization=NORM_MPEGTS, last_sync_at=now)
    seed.make_account(name='Beta', url_normalization=NORM_DISABLED, last_sync_at=now)

    def channel(name, **kw):
        kw.setdefault('last_seen_at', now)
        return seed.make_channel(acct, name=name, **kw)

    espn2 = channel('US| ESPN2 HD', category_name='Sports', health_score=99.5, in_guide=True)
    discovery = channel('Discovery Channel', category_name='Docs', health_score=40.0)
    channel('Test Card', category_name='Docs')
    channel('Radio Mount', category_name='Radio', health_score=70.0, url_normalizable=False)
    dup_high = channel('Sky Sports Action', category_name='Sports', health_score=99.0)
    dup_low = channel('Sky Sports Action HD', category_name='Sports', health_score=10.0)
    for ch in (espn2, dup_high, dup_low):
        ch.stream_url = 'http://example.test/live/user1/pass1/77'
    duplicate_streams.recompute()
    channel('Gone Fishing TV', category_name='Docs', health_score=55.0,
            last_seen_at=now - timedelta(days=30))

    db.session.add(EPGEntry(
        provider_channel_id=discovery.provider_channel_id, title='Wembley Cup Final', sub_title='Semi Final',
        description='Liverpool play at Wembley',
        start_time=now - timedelta(minutes=10), stop_time=now + timedelta(minutes=50)))
    # Two more showings ON THE SAME CHANNEL, so the airing grain has all three record
    # states to draw without changing which CHANNELS have EPG data - the `noepg` standing
    # option counts channels, and giving another channel an entry would move every
    # channel-grain observation in this module.
    db.session.add(EPGEntry(
        provider_channel_id=discovery.provider_channel_id, title='Yesterday Match', sub_title='Replay',
        start_time=now - timedelta(hours=4), stop_time=now - timedelta(hours=3)))
    upcoming = EPGEntry(
        provider_channel_id=discovery.provider_channel_id, title='Tomorrow Final', sub_title='Live',
        start_time=now + timedelta(days=1), stop_time=now + timedelta(days=1, hours=2))
    db.session.add(upcoming)
    # Thirty hours either side of now, which is on two calendar days in every timezone.
    db.session.add(EPGEntry(
        provider_channel_id=discovery.provider_channel_id, title='Marathon Across Midnight',
        start_time=now - timedelta(hours=30), stop_time=now + timedelta(hours=30)))
    db.session.flush()
    # A SCHEDULED recording overlapping that one, so `record_state` is 'scheduled' on it
    # and 'none' on its two neighbours - the per-showing distinction the payload exists
    # to make (DESIGN-channel-search.md 9.4).
    seed.make_recording(status='SCHEDULED', channel_id=discovery.id,
                        start_time=upcoming.start_time, stop_time=upcoming.stop_time)
    tag = Tag(name='sports-tag')
    db.session.add(tag)
    db.session.flush()
    db.session.add(TagPattern(tag_id=tag.id, pattern='ESPN'))
    seed.make_group(name='Fox', members=[espn2, discovery])
    db.session.commit()


def _uncarried_rows():
    """The real answer of a search that lists a channel no account has a row for
    (dev/changelog/2048), from a corpus of its own: a provider with a lineup changes what
    every other fixture's search leaves out, so it is not seeded into the shared one."""
    from app import account_links, provider_lineups
    from tests.support.lineups import line
    t = make_test_app()
    ctx = t.app.app_context()
    ctx.push()
    try:
        now = datetime.utcnow()
        acct = seed.make_account(name='Northwind One', last_sync_at=now)
        db.session.commit()
        provider = account_links.create_provider('Northwind', [acct.id])[0]
        ch = seed.make_channel(acct, name='Sports One', last_seen_at=now, provider_channel=False)
        ch.stream_url = ch.raw_stream_url = 'http://example.test/live/u/p/10.ts'
        ch.provider_stream_id = '10'
        db.session.commit()
        duplicate_streams.recompute()
        db.session.commit()
        lineup = provider_lineups.add(provider_lineups.provider_owner(provider.id), 'Curated',
                                      'https://lists.example/curated/secret-token')
        db.session.commit()
        provider_lineups.store_lines(lineup, [
            line(10, 'Sports One', 'Sports'), line(90, 'Movie Vault', 'Movies'),
            line(90, 'Film Vault', 'Classics')])
        db.session.commit()
        resp = t.client.get('/api/channels/search?facets=&standing=showuncarried&' + SHOW_ALL)
        if resp.status_code != 200:
            raise AssertionError(f'the uncarried search returned {resp.status_code}')
        return resp.get_data(as_text=True)
    finally:
        ctx.pop()
        t.cleanup()


def _run_harness():
    """Render the page and the endpoints for real, then hand them to node."""
    uncarried = _uncarried_rows()
    t = make_test_app()
    ctx = t.app.app_context()
    ctx.push()
    try:
        _seed_corpus()
        with tempfile.TemporaryDirectory() as tmp:
            page = t.client.get('/channels')
            if page.status_code != 200:
                raise AssertionError(f'/channels returned {page.status_code}')
            with open(os.path.join(tmp, 'page.html'), 'w') as fh:
                fh.write(page.get_data(as_text=True))
            for name, url in _FIXTURES.items():
                resp = t.client.get(url)
                if resp.status_code != 200:
                    raise AssertionError(f'{url} returned {resp.status_code}')
                with open(os.path.join(tmp, name), 'w') as fh:
                    fh.write(resp.get_data(as_text=True))
            with open(os.path.join(tmp, 'rows_uncarried.json'), 'w') as fh:
                fh.write(uncarried)
            proc = subprocess.run(['node', HARNESS, tmp, REPO], capture_output=True,
                                  text=True, cwd=REPO, timeout=300)
        if proc.returncode != 0 and not proc.stdout.strip():
            raise AssertionError(f'the jsdom harness failed:\n{proc.stderr}')
        result = json.loads(proc.stdout)
        if 'harness_error' in result:
            raise AssertionError(f'the jsdom harness threw:\n{result["harness_error"]}')
        return result
    finally:
        ctx.pop()
        t.cleanup()


def _observations():
    """The harness's report, run once. A run that failed is kept and raised again for every
    class: running it again each time took half a minute a class to fail the same way."""
    global _RESULT
    if _RESULT is None:
        try:
            _RESULT = _run_harness()
        except Exception as exc:  # kept whatever it is: every class must fail on it, once
            _RESULT = exc
    if isinstance(_RESULT, Exception):
        raise _RESULT
    return _RESULT


@unittest.skipIf(shutil.which('node') is None, 'node not installed')
@unittest.skipIf(not os.path.isdir(JSDOM), 'jsdom not installed (npm install)')
class _PageJs:
    """Mixin, not a TestCase: unittest collects every TestCase subclass in a module, so a
    shared base with test methods on it would run once more against no scenario. The skip
    decorators above are inherited by the real classes with it."""

    SCENARIO = ''

    @classmethod
    def setUpClass(cls):
        cls.obs = _observations()[cls.SCENARIO]

    def test_the_page_booted_without_throwing(self):
        """Every other assertion in the class is worthless if this one fails: a page
        whose JS died renders exactly the markup the server sent."""
        self.assertEqual(self.obs['errors'], [])


class NameNoticeTests(_PageJs, unittest.TestCase):
    """The Programs notice for channels that match by name and have nothing scheduled
    (dev/changelog/1437). Its number is the answer for the search its button opens."""

    SCENARIO = 'name_notice'
    LINE = ("If you can't find what you're looking for below, you may be looking for one of "
            'these channels. Take a look at all 21 in the Channel Search.')

    def test_it_is_the_first_row_under_the_column_headers(self):
        self.assertGreater(self.obs['listings_on_screen'], 0)
        notice = self.obs['with_rows']
        self.assertTrue(notice['shown'])
        self.assertEqual((notice['after'], notice['before']), ('ahead', 'ch-list'))

    def test_it_says_the_agreed_words_with_only_the_first_line_bold(self):
        notice = self.obs['with_rows']
        self.assertEqual(notice['title'],
                         '21 channels match your search but have no scheduled listings.')
        self.assertIn('which is common with live sports.', notice['sub'])
        self.assertIn(self.LINE, notice['sub'])
        self.assertFalse(notice['bold_in_sub'])
        self.assertEqual(notice['button'].strip(), 'Search Channels')

    def test_it_stays_out_of_the_count_line(self):
        self.assertFalse(self.obs['count_line_mentions_it'])

    def test_it_counts_the_channels_search_the_flip_would_run(self):
        asked = self.obs['destination']
        self.assertNotIn('grain', asked)
        self.assertEqual(asked['f.listings'], ['none'])
        self.assertEqual(asked['in'], ['name'])
        self.assertEqual(asked['sort'], [self.obs_catalog_channels()['default_sort']])
        self.assertEqual(asked['standing'], sorted(self.obs_catalog_channels()['default_standing']))

    def test_it_is_cancellable_and_goes_out_behind_the_rows(self):
        request = self.obs['request']
        self.assertTrue(request['has_sid'])
        self.assertEqual(request['seq'], request['row_seq'])
        self.assertTrue(request['after_the_rows'])

    def obs_catalog_channels(self):
        return _observations()['catalog_by_grain']['channels']

    def test_the_button_lands_on_exactly_what_was_counted(self):
        after = self.obs['after_click']
        self.assertEqual(after['errors'], [])
        self.assertEqual(after['grain'], [])
        self.assertEqual(after['listings'], ['none'])
        self.assertTrue(after['same_search_as_counted'])
        self.assertFalse(after['notice'])

    def test_the_chip_it_leaves_reads_as_one_phrase(self):
        """It read "Listings is None scheduled" (dev/changelog/1450)."""
        chip = self.obs['listings_chip']
        self.assertEqual(chip['text'], 'No scheduled listings')
        self.assertEqual(chip['tip'], 'Channels with nothing in the guide that has not ended yet.')
        self.assertFalse(chip['neg'])

    def test_the_excluded_chip_reads_the_other_way_round_and_is_not_tinted(self):
        """A red "Has scheduled listings" would read as the opposite of what it does."""
        self.assertEqual(self.obs['listings_chip_excluded_errors'], [])
        chip = self.obs['listings_chip_excluded']
        self.assertEqual(chip['text'], 'Has scheduled listings')
        self.assertEqual(chip['tip'],
                         'Channels with something in the guide that has not ended yet.')
        self.assertFalse(chip['neg'])

    def test_the_parked_chip_on_programs_reads_as_the_phrase_too(self):
        chip = self.obs['listings_chip_parked']
        self.assertEqual(chip['text'], 'No scheduled listings')
        self.assertTrue(chip['parked'])
        self.assertIn('which is not the tab you are on', chip['tip'])

    def test_the_filter_stays_behind_on_programs_and_comes_back_with_channels(self):
        back = self.obs['back_on_programs']
        self.assertEqual(back['listings_sent'], [])
        self.assertTrue(back['notice']['shown'])
        self.assertEqual(self.obs['channels_again_listings'], ['none'])

    def test_with_no_listings_it_leads_the_empty_state_and_does_not_say_below(self):
        notice = self.obs['no_rows']
        self.assertTrue(self.obs['no_rows_empty_state'])
        self.assertEqual(notice['before'], 'all-empty')
        self.assertIn('You may be looking for one of these channels. Take a look at all 3 in '
                      'the Channel Search.', notice['sub'])
        self.assertNotIn('below', notice['sub'])

    def test_one_channel_reads_as_one(self):
        self.assertEqual(self.obs['one']['title'],
                         '1 channel matches your search but has no scheduled listings.')
        self.assertIn('You may be looking for this channel. Take a look at it in the Channel '
                      'Search.', self.obs['one']['sub'])
        self.assertIn("If you can't find what you're looking for below, you may be looking for "
                      'this channel.', self.obs['one_below']['sub'])

    def test_two_channels_read_as_both_and_many_are_formatted(self):
        self.assertIn('Take a look at both in the Channel Search.', self.obs['two']['sub'])
        self.assertIn('4,260 channels match', self.obs['many']['title'])
        self.assertIn('all 4,260', self.obs['many']['sub'])

    def test_it_is_silent_when_nothing_matches_by_name(self):
        self.assertFalse(self.obs['zero'])

    def test_it_does_not_even_ask_when_it_could_not_apply(self):
        for case in ('nothing_typed', 'only_excluded', 'quoted_excluded', 'name_unticked',
                     'channels_tab'):
            with self.subTest(case):
                self.assertEqual(self.obs[case], {'shown': False, 'asked': 0})

    def test_a_declined_count_draws_nothing(self):
        self.assertEqual(self.obs['declined'], {'shown': False, 'asked': 1})

    def test_it_waits_for_its_number(self):
        self.assertFalse(self.obs['while_counting'])
        self.assertTrue(self.obs['after_counting'])

    def test_a_scope_you_chose_crosses_like_the_tab_switch_carries_it(self):
        self.assertEqual(self.obs['chosen_scope_crosses'], ['name', 'cat'])

    def test_a_programs_only_filter_does_not_change_the_number(self):
        self.assertTrue(self.obs['when']['notice']['shown'])
        self.assertFalse(self.obs['when']['destination_has_when'])

    def test_the_ended_option_does_not_change_the_number(self):
        self.assertTrue(self.obs['past']['notice'])
        self.assertEqual(self.obs['past']['standing'], ['shownoepg', 'showuntested'])

    def test_a_rule_preview_says_a_rule_will_not_record_them(self):
        self.assertIn('A rule records listings, so it will not record these channels.',
                      self.obs['rule']['sub'])
        self.assertNotIn('A rule records', self.obs['with_rows']['sub'])

    def test_a_phone_gets_the_same_notice_above_its_cards(self):
        phone = self.obs['phone']
        self.assertEqual(phone['errors'], [])
        self.assertGreater(phone['cards'], 0)
        self.assertIn(self.LINE, phone['notice']['sub'])
        self.assertEqual(phone['notice']['before'], 'ch-list')


class BootTests(_PageJs, unittest.TestCase):
    """First paint, once the JS has actually run."""

    SCENARIO = 'boot'

    def test_the_config_object_is_reachable_as_a_window_property(self):
        """dev/docs/BUGS.md 2026-07-30 05:15 PM - a bare top-level `const` is a lexical
        binding, never `window.X`, and the whole page died on the first line."""
        self.assertTrue(self.obs['config_is_a_window_property'])

    def test_the_catalog_is_fetched_once_and_the_rows_follow(self):
        self.assertTrue(self.obs['fetched_catalog'])
        self.assertGreater(self.obs['row_count'], 0)

    def test_the_rows_are_fetched_with_no_facets_and_the_counts_follow_behind(self):
        """46ms against 667ms on the production database (dev/changelog/396). `facets=`
        is the only spelling of "count nothing" - absent means "count everything".

        ONE row request, not two. The rail used to be fetched from this same endpoint with
        `facets=<dims>&counts=0`, so the LIMIT-100 page query ran twice per keystroke and
        the second set of rows was discarded - ~3.4s of pure waste per unindexed airing
        keystroke on the live database. The rail has its own endpoint now
        (dev/changelog/676); `facet_dims_requested` below reads from it."""
        self.assertIn('facets=&', self.obs['rows_request'] + '&')
        self.assertEqual(self.obs['search_request_count'], 1,
                         'the page still fetches the row query more than once per paint')
        self.assertTrue(self.obs['facet_dims_requested'],
                        'the rail request asked for no facet counts at all')

    def test_the_rail_renders_one_card_per_visible_dimension(self):
        self.assertEqual(self.obs['rail_facets'],
                         [d['key'] for d in _observations()['catalog_dimensions']])

    def test_the_standing_options_are_the_rails_footer(self):
        self.assertTrue(self.obs['rail_has_standing_card'])

    def test_an_uncounted_facet_value_reads_as_not_counted_never_as_zero(self):
        """A dimension absent from `facets_counted` means "not requested". Rendering it
        as 0 would tell the user there are no Sports channels while the list shows
        them."""
        glyphs = set(self.obs['rail_uncounted_glyphs'])
        self.assertTrue(glyphs, 'nothing rendered as uncounted on the first paint')
        self.assertEqual(glyphs, {'--'})

    def test_the_well_starts_as_an_invitation_not_a_status_line(self):
        self.assertIn('add a filter', self.obs['well_html'])

    def test_all_words_is_the_default_match_mode(self):
        """Read off the JOINED control, which is the one live copy above the breakpoint
        since dev/changelog/811. The segmented spelling that used to sit beside the box is
        gone rather than hidden - it was a second live match-mode control on the same line,
        which is exactly the duplication that round removed from the chip row."""
        self.assertIn('All words', self.obs['words_join_html'])
        self.assertNotIn('Any word ', self.obs['words_join_html'].split('<div class="menu"')[0])

    def test_the_columns_picker_lists_every_column_with_the_defaults_ticked(self):
        """Nine columns, four of them on by default - Channel is pinned first and is
        deliberately not in the picker at all.

        The four are Health, Now airing, Groups and Account (dev/changelog/860). Status
        used to lead that set and is not in this list at all any more: it was a fixed 150px
        track that is blank on nearly every row, and its five badges moved to the name cell
        where they cost nothing on a row that has none."""
        self.assertEqual(len(self.obs['column_items']), 9)
        self.assertNotIn('status', self.obs['column_items'])
        self.assertEqual(sorted(self.obs['hidden_columns']),
                         sorted(['category', 'sid', 'tvg', 'url', 'tags']))
        self.assertNotIn('name', self.obs['column_items'])

    def test_only_the_registrys_own_sorts_get_a_sortable_header(self):
        """`airing`, `groups` and `tags` are not server-sortable (dev/changelog/396):
        sorting the current page instead would reorder 100 rows out of 134,399 and call it
        a sort."""
        self.assertTrue(self.obs['sortable_headers'])
        for key in self.obs['sortable_headers']:
            self.assertIn(key, _observations()['catalog_sorts'])
        for key in ('airing', 'groups', 'tags'):
            self.assertNotIn(key, self.obs['sortable_headers'])

    def test_the_selection_bar_starts_hidden(self):
        self.assertFalse(self.obs['selection_bar_shown'])


class SearchBoxTests(_PageJs, unittest.TestCase):
    """The chips, the scope switches and the + Filter popover."""

    SCENARIO = 'box'

    def test_typed_text_is_one_chip_carrying_the_whole_query(self):
        self.assertIn('cs-chip', self.obs['text_chip_html'])
        self.assertIn('espn wembley', self.obs['text_chip_html'])
        self.assertIn('data-rm="__alltext"', self.obs['text_chip_html'])
        self.assertEqual(self.obs['text_sent'], ['espn wembley'])

    def test_the_chip_class_is_cs_chip_and_never_the_toolbars_chip(self):
        """Production's `.chip` is the toolbar filter pill - a different component. Two
        meanings for one class name is how a future promotion breaks a page nobody was
        looking at."""
        self.assertNotIn('class="chip ', self.obs['text_chip_html'])
        self.assertNotIn('class="chip"', self.obs['text_chip_html'])

    def test_focusing_the_box_opens_the_scope_pane_and_the_suggestions(self):
        self.assertTrue(self.obs['sugg_open'])
        self.assertIn('Search in', self.obs['sugg_html'])
        self.assertNotIn('Searching in', self.obs['sugg_html'],
                         'one name for the scope control (dev/changelog/1276)')

    def test_the_placeholder_says_what_the_scope_matches(self):
        """A fixed "Search channels and what is on them" over a name-only default scope
        told a first-time user a different scope from the chip and the results line
        (dev/changelog/1276)."""
        self.assertEqual('Search by channel name', self.obs['placeholder_default'])
        self.assertEqual('Search 3 fields', self.obs['placeholder_three_fields'])

    def test_every_registry_field_gets_a_switch_and_none_is_disabled(self):
        """Description search ships working and indexed (dev/changelog/395), so the
        "unavailable" treatment the mockups carried is a defect, not a leftover: UI text
        describing backend behaviour that is no longer true."""
        self.assertEqual(self.obs['sugg_field_switches'],
                         [f['key'] for f in _observations()['catalog_fields']])
        self.assertEqual(self.obs['sugg_disabled_switches'], 0)
        self.assertNotIn('no index', self.obs['sugg_html'].lower())

    def test_switching_a_field_on_writes_registry_order_not_click_order(self):
        """`in` is part of the URL, so a shared link must not depend on which switch was
        flipped first."""
        self.assertEqual(self.obs['fields_after_tick'], ['name', 'epg-title', 'epg-desc'])

    def test_turning_every_field_off_keeps_one_on_and_says_so(self):
        self.assertEqual(self.obs['fields_after_all_off'], ['name'])
        self.assertTrue(any('Channel name stayed on' in t for t in self.obs['toasts_after_all_off']),
                        self.obs['toasts_after_all_off'])

    def test_the_filter_popover_offers_every_visible_dimension_and_no_hidden_one(self):
        visible = [d['key'] for d in _observations()['catalog_dimensions']]
        self.assertEqual(self.obs['popover_dims'], visible)
        self.assertNotIn('chan', self.obs['popover_dims'])

    def test_plus_filter_opens_the_side_panel_with_every_visible_dimension(self):
        """+ Filter opens what Filters opens (dev/changelog/2196), not a popover of its own."""
        visible = [d['key'] for d in _observations()['catalog_dimensions']]
        self.assertTrue(self.obs['add_opens_panel'])
        self.assertFalse(self.obs['add_opens_popover'])
        self.assertEqual(self.obs['panel_dims'], visible)

    def test_the_popover_survives_drilling_in_and_picking_a_value(self):
        """dev/docs/BUGS.md 2026-07-30 05:15 PM - every branch of the panel's handler
        rewrites the panel, which DETACHES the clicked node, so util.js's document closer
        found no `.menu.open` ancestor and shut the popover on every pick. Any panel that
        rebuilds itself on click needs its own e.stopPropagation()."""
        self.assertTrue(self.obs['popover_open_after_open'])
        self.assertTrue(self.obs['popover_open_after_drilling_in'])
        self.assertTrue(self.obs['popover_offers_values'])

    def test_picking_a_value_filters_and_chips_it(self):
        self.assertEqual(self.obs['filters_after_pick'], [self.obs['picked_value']])
        self.assertIn('cs-chip', self.obs['well_after_pick'])

    def test_removing_the_chip_takes_the_filter_out_of_the_search(self):
        self.assertEqual(self.obs['filters_after_chip_removed'], [])

    def test_any_word_reaches_the_request(self):
        self.assertEqual(self.obs['match_after_any'], ['any'])

    def test_clear_all_clears_the_text_and_the_filters_but_not_the_scope(self):
        """"Search in" is a scope, not a filter - clearing it would silently change what
        counts as a match. The page says so in the toast."""
        after = self.obs['after_clear_all']
        self.assertNotIn('q', after)
        self.assertNotIn('f.cat', after)


class SuggestionZeroResultTests(_PageJs, unittest.TestCase):
    """dev/docs/BUGS.md 2026-08-12 - the "Filter by" suggestion menu must not offer a
    value that would return 0 results under the facet counts already loaded. Beta has no
    channels at all, so its account id is genuinely absent from `facets.acct` (a real 0,
    not the "--" not-yet-counted state)."""

    SCENARIO = 'suggestion_facets'

    def test_a_value_with_a_real_zero_count_is_not_suggested(self):
        self.assertNotIn('Beta', self.obs['sugg_html_zero_count'])

    def test_a_value_with_a_real_nonzero_count_is_still_suggested(self):
        self.assertIn('Alpha', self.obs['sugg_html_nonzero_count'])
        # Alpha's four channels: three of its six listed rows are one stream, and a stream
        # is one channel (dev/changelog/2030).
        self.assertIn('>4<', self.obs['sugg_html_nonzero_count'])


class EmptyCategoryTests(_PageJs, unittest.TestCase):
    """A provider category nothing in the search counts is left out of the rail, the + Filter
    popover and the phone's Filters sheet, behind one line that says how many and brings them
    back (dev/changelog/1949). On prod 848 of 1,776 categories had every channel hidden and
    sat in the list at 0. Radio is a real one here, its one channel kept out by a standing
    option; two catalog-only names stand in for categories with no channel at all."""

    SCENARIO = 'empty_category'

    def test_the_category_facet_was_counted(self):
        self.assertTrue(self.obs['counted'])

    def test_the_rail_leaves_out_a_category_counting_zero_and_says_how_many(self):
        self.assertEqual(self.obs['rail_values'], ['Docs', 'Sports'])
        self.assertIn('3 categories with nothing in this search are not listed',
                      self.obs['rail_note'])
        self.assertIn('Show them', self.obs['rail_note'])

    def test_show_them_lists_every_category_in_its_place(self):
        self.assertEqual(self.obs['rail_values_shown'],
                         ['Docs', 'Radio', 'Sports', 'Zero Land', 'Zero Two'])
        self.assertIn('Hide the 3 categories', self.obs['rail_note_shown'])

    def test_a_category_in_the_filter_stays_listed_when_folded(self):
        self.assertEqual(self.obs['filter_after_exclude'], ['Zero Land'])
        self.assertEqual(self.obs['rail_values_folded_with_one_excluded'],
                         ['Docs', 'Sports', 'Zero Land'])
        self.assertIn('2 categories with nothing in this search are not listed',
                      self.obs['rail_note_folded_with_one_excluded'])

    def test_the_popover_folds_the_same_way(self):
        self.assertEqual(self.obs['pop_values'], ['Docs', 'Sports'])
        self.assertIn('3 categories with nothing in this search', self.obs['pop_note'])
        self.assertEqual(self.obs['pop_values_shown'],
                         ['Docs', 'Radio', 'Sports', 'Zero Land', 'Zero Two'])
        self.assertTrue(self.obs['pop_open_after_show'])

    def test_the_phone_sheet_folds_the_same_way(self):
        self.assertEqual(self.obs['sheet_values'], ['Docs', 'Sports'])
        self.assertIn('3 categories with nothing in this search', self.obs['sheet_note'])
        self.assertEqual(self.obs['sheet_values_shown'],
                         ['Docs', 'Radio', 'Sports', 'Zero Land', 'Zero Two'])

    def test_an_uncounted_category_facet_lists_everything(self):
        self.assertEqual(self.obs['uncounted_values'],
                         ['Docs', 'Radio', 'Sports', 'Zero Land', 'Zero Two'])
        self.assertEqual(self.obs['uncounted_note'], '')

    def test_the_page_raised_no_errors(self):
        self.assertEqual(self.obs['errors'], [])


class PhoneMarksTests(_PageJs, unittest.TestCase):
    """Search on a phone (dev/changelog/2004): a card draws the desktop row's small marks,
    every one on its own line, where it drew word chips; the airing card keeps its recording
    state as a word; a grain pill's "Search " is a span a portrait phone can drop."""

    SCENARIO = 'phone_marks'

    def test_a_card_draws_every_mark_and_no_count(self):
        """In the row's own order: with nothing folded, the marks that act need not lead."""
        self.assertEqual(self.obs['card_marks'], [
            'Also listed under another name', 'In Guide', 'In guide via Fox', 'New 2026-12-10',
            'Hidden, deferred', 'Note'])

    def test_a_card_draws_no_word_chips(self):
        self.assertEqual(self.obs['card_word_chips'], 0)

    def test_an_airing_card_marks_its_group_first_and_says_its_recording_in_words(self):
        self.assertEqual(self.obs['acard_marks'][:2], ['Merged channel', '1080p'])
        self.assertEqual(self.obs['acard_words'], ['Scheduled'])

    def test_a_programs_cards_channel_row_draws_every_mark(self):
        self.assertEqual(self.obs['chan_row_marks'],
                         ['Also listed under another name', 'In Guide', 'In guide via Fox',
                          'New 2026-12-10'])

    def test_the_pills_verb_is_its_own_span(self):
        self.assertEqual(self.obs['pill_verbs'], ['Search ', 'Search '])
        self.assertEqual(self.obs['pill_words'], ['\U0001f4faSearch Channels', '\U0001f4c5Search Programs (EPG)'])


class SearchedMarksTests(_PageJs, unittest.TestCase):
    """dev/changelog/2470: "Nbc" searched in Channel name marked NBC in every category chip,
    so a row found under another of its names read as found by its category."""

    SCENARIO = 'searched_marks'

    def test_the_other_name_is_a_line_with_the_typed_text_marked(self):
        for form in ('desktop', 'phone'):
            with self.subTest(form=form):
                self.assertEqual(self.obs[form]['line'], 'Also listed as NBC <Philadelphia>')
                self.assertEqual(self.obs[form]['line_marks'], ['NBC'])
                self.assertEqual(self.obs[form]['also_icons'], 0)

    def test_a_category_is_marked_only_while_it_is_searched(self):
        for form in ('desktop', 'phone'):
            with self.subTest(form=form):
                self.assertEqual(self.obs[form]['cats'], 2)
                self.assertEqual(self.obs[form]['cat_marks'], [])
        self.assertEqual(self.obs['with_category']['cat_marks'], ['NBC'])
        self.assertEqual(self.obs['with_category']['line_marks'], ['NBC'])
        self.assertEqual(self.obs['category_only']['cat_marks'], ['NBC'])
        self.assertEqual(self.obs['category_only']['line_marks'], [])

    def test_a_showings_channel_says_it_once(self):
        self.assertEqual(self.obs['air_desktop']['lines'], ['Also listed as NBC <Philadelphia>'])
        self.assertEqual(self.obs['air_phone']['lines'], ['Also listed as NBC <Philadelphia>'])
        self.assertEqual(self.obs['air_phone']['badge_icons'], 0)

    def test_a_program_title_is_marked_only_while_it_is_searched(self):
        self.assertEqual(self.obs['air_desktop']['title_marks'], ['NBC'])
        self.assertEqual(self.obs['air_phone']['title_marks'], ['NBC'])
        self.assertEqual(self.obs['air_name_only']['title_marks'], [])

    def test_no_errors(self):
        self.assertEqual(self.obs['errors'], [])


class RestyleTests(_PageJs, unittest.TestCase):
    """Search's restyle (dev/changelog/2003): a desktop row's badges as small marks after the
    name, its lead the channel's logo on its light tile, the filters in a side panel the well's
    Filters button opens, and a Sort button."""

    SCENARIO = 'restyle'

    def test_three_marks_then_a_count_carrying_the_rest(self):
        """The mark that acts (In guide via's link) comes first, so the one folded into "+N"
        is never a control its tooltip can only describe."""
        self.assertEqual(self.obs['marks'],
                         ['In guide via Fox', 'Also listed under another name', 'In Guide'])
        self.assertEqual(self.obs['more_text'], '+3')
        self.assertEqual(self.obs['more_label'],
                         '3 more: New 2026-12-10, Hidden, deferred, Note')
        self.assertIn('Backup feed for the late game', self.obs['more_tip'])

    def test_a_desktop_name_cell_draws_no_word_chips(self):
        self.assertEqual(self.obs['chips_in_desktop_name_cells'], 0)

    def test_the_other_names_mark_lists_them_with_their_accounts(self):
        """dev/changelog/2030: one stream two accounts name differently is one row, and the
        row says what else it is called."""
        self.assertIn('Also listed as:', self.obs['also_tip'])
        self.assertIn('Other name   (Beta)', self.obs['also_tip'])

    def test_a_row_found_under_another_name_leads_with_which(self):
        """The search matched a name the row does not show, so a line under the shown one
        says it in words, in place of the mark."""
        self.assertEqual(self.obs['matched_as_line'], 'Also listed as Other name')
        self.assertFalse([m for m in self.obs['matched_as_marks'] if m.startswith('Also listed')])
        self.assertIn('Your search matched the name Beta gives this channel',
                      self.obs['matched_as_tip'])
        self.assertEqual(self.obs['restyle_extra_errors'], [])

    def test_the_account_cell_draws_one_account_and_names_the_rest_in_its_count(self):
        """dev/docs/BUGS.md 2026-12-14 @ 05:59 PM: the cell is one line of fixed width, and a
        pill per account ran past it, cut off with no way to reach the others."""
        self.assertEqual(self.obs['account_pills'], ['Alpha'])
        self.assertEqual(self.obs['account_more_text'], '+1')
        tip = self.obs['account_more_tip']
        self.assertIn('On 2 accounts.', tip)
        self.assertIn('Beta: "Other name" in Sky (not in its feed right now)', tip)

    def test_a_card_draws_every_account(self):
        self.assertEqual(self.obs['card_account_pills'], ['Alpha', 'Beta'])

    def test_the_category_cell_is_a_chip_per_category(self):
        self.assertEqual(self.obs['category_chips'], ['Sports', 'Sky'])
        self.assertEqual(self.obs['plain_row_category_chips'], 0)

    def test_a_category_only_another_account_gives_it_is_still_shown(self):
        """The Category filter and its count find the channel under it, so the cell cannot
        read as no category."""
        self.assertTrue(self.obs['other_accounts_only_category'])

    def test_a_channel_with_a_logo_shows_it_on_its_tile(self):
        """It drew the name's first letter whatever the channel had."""
        self.assertEqual(self.obs['logo_src'], '/api/channels/1/logo?v=0000abcd')

    def test_a_channel_without_one_shows_its_initials(self):
        self.assertEqual(self.obs['no_logo_initials'], 'ZZ')

    def test_the_rail_waits_hidden_in_the_page_and_is_built(self):
        self.assertTrue(self.obs['rail_hidden_at_load'])
        self.assertEqual(self.obs['rail_home_at_load'], 'cs-wrap')
        self.assertGreater(self.obs['rail_built_while_closed'], 0)

    def test_the_filters_button_opens_the_rail_in_the_side_panel(self):
        self.assertTrue(self.obs['filters_btn'])
        self.assertTrue(self.obs['rail_in_panel'])
        self.assertEqual(self.obs['panel_title'], 'Filters')
        self.assertTrue(self.obs['rail_shown_in_panel'])
        self.assertEqual(self.obs['btn_expanded'], 'true')

    def test_a_pick_in_the_panel_filters_and_the_panel_stays(self):
        self.assertTrue(self.obs['inc_key'])
        self.assertIn(f"f.{self.obs['inc_key']}", self.obs['params_after_pick'])
        self.assertTrue(self.obs['rail_still_in_panel_after_pick'])

    def test_closing_the_panel_puts_the_rail_back_hidden(self):
        self.assertEqual(self.obs['rail_home_after_close'], 'cs-wrap')
        self.assertTrue(self.obs['rail_hidden_after_close'])
        self.assertTrue(self.obs['panel_hidden_after_close'])

    def test_sort_names_the_order_and_offers_exactly_the_sortable_headings(self):
        """Only columns that are on: a sort by a column nobody can see is the state
        guardSortAgainstHidden() refuses. Category is off by default."""
        self.assertIn('Channel', self.obs['sort_btn_text'])
        self.assertEqual(sorted(self.obs['sort_keys']), sorted(self.obs['sortable_heads']))
        self.assertNotIn('category', self.obs['sort_keys'])

    def test_a_pick_in_the_sort_menu_resorts_and_a_second_reverses(self):
        self.assertEqual(self.obs['sort_after_menu'], ['health'])
        self.assertIn('Health', self.obs['sort_btn_after_menu'])
        self.assertEqual(self.obs['sort_after_repick'], ['-health'])

    def test_a_heading_click_sorts_through_the_menu(self):
        self.assertEqual(self.obs['sort_after_heading'], ['account'])
        self.assertIn('Account', self.obs['sort_btn_after_heading'])

    def test_on_a_phone_the_button_opens_the_filters_sheet(self):
        self.assertTrue(self.obs['phone_sheet'])
        self.assertFalse(self.obs['phone_panel'])

    def test_the_page_raised_no_errors(self):
        self.assertEqual(self.obs['errors'], [])


class TableTests(_PageJs, unittest.TestCase):
    """The columns picker, the sort guard, the selection Map and the row actions."""

    SCENARIO = 'table'

    def test_showing_a_column_adds_it_to_the_header_and_to_every_row(self):
        self.assertNotIn('Category', ' '.join(self.obs['header_before']))
        self.assertIn('Category', ' '.join(self.obs['header_after_showing_category']))
        # 3 pinned cells (tick, logo, Channel) + the visible columns, and NO action cell -
        # this grain's rows carry no action since dev/changelog/860, and an empty trailing
        # track on every row is exactly the width this table did not have.
        self.assertEqual(self.obs['row_cell_count'], 3 + self.obs['visible_column_count'])
        self.assertEqual(self.obs['head_cell_count'], self.obs['row_cell_count'],
                         'the header and a row are separate grid containers - a cell count '
                         'that differs slides every label off its column')

    def test_the_column_setup_persists_to_the_server_not_to_local_storage(self):
        """DESIGN.md 3.11 - column setup follows the user across browsers, through the
        same generic /api/user-prefs row the recordings list uses."""
        self.assertIn('/api/user-prefs/channel_search_columns', self.obs['column_pref_url'])
        value = self.obs['column_pref_value']
        self.assertIsInstance(value.get('order'), list)
        self.assertNotIn('category', value.get('hidden'))

    def test_clicking_a_sortable_header_sorts_the_whole_result_set(self):
        self.assertTrue(self.obs['category_is_sortable'])
        self.assertEqual([s.lstrip('-') for s in self.obs['sort_after_click']], ['category'])

    def test_hiding_the_column_a_sort_runs_on_falls_back_to_channel_and_says_so(self):
        """A sort whose column is off screen is a silent state. Channel is pinned and
        cannot be hidden, so it is the only fallback that is always visible - and the
        order moved, so the page number no longer points at the same slice."""
        self.assertNotIn('category', [s.lstrip('-') for s in self.obs['sort_after_hiding_the_column']])
        self.assertTrue(any('sorted by Channel' in t
                            for t in self.obs['toasts_after_hiding_the_column']),
                        self.obs['toasts_after_hiding_the_column'])
        self.assertIn(self.obs['page_after_hiding_the_column'], ([], ['1']))

    def test_the_four_unsortable_columns_stay_unsortable_when_shown(self):
        for key in ('airing', 'status', 'groups', 'tags'):
            self.assertNotIn(key, self.obs['sortable_headers'])
        for key in self.obs['sortable_headers']:
            self.assertIn(key, self.obs['catalog_sorts'])

    def test_ticking_a_row_raises_the_bar_and_every_button_counts_it(self):
        self.assertTrue(self.obs['bar_shown_at_one'])
        for label in self.obs['buttons_at_one']:
            self.assertIn('(1)', label)

    def test_select_all_is_the_page_and_the_header_tick_agrees(self):
        """It cannot select 134,399 rows it has never fetched, so it selects the page."""
        self.assertTrue(self.obs['all_rows_ticked'])
        self.assertIn(f'({self.obs["page_row_count"]})', self.obs['buttons_after_select_all'])
        self.assertTrue(self.obs['header_tick_reflects_page'])

    def test_the_selection_survives_a_new_search_and_the_bar_says_how_many_are_out_of_view(self):
        self.assertIn(f'({self.obs["page_row_count"]})', self.obs['buttons_after_a_new_search'])
        self.assertIn('not in the current results', self.obs['selection_note'])

    def test_deselect_all_empties_the_selection_and_the_note(self):
        self.assertFalse(self.obs['bar_after_deselect'])
        self.assertEqual(self.obs['note_after_deselect'], '')

    def test_every_row_is_a_link_to_its_channel(self):
        self.assertGreater(self.obs['open_channel_targets'], 0)
        self.assertEqual(self.obs['logo_open_targets'], 0)

    def test_a_row_in_the_guide_only_through_a_group_says_which_group(self):
        """dev/changelog/759. `in_guide` is "has a row of its own" and nothing else since
        dev/changelog/751, while the "In your guide" filter matches the wider guide SCOPE -
        so before this badge a row could be filtered in and still have nothing on it that
        agreed. Discovery is a member of the in-guide group Fox with no row of its own."""
        self.assertTrue(self.obs['guide_via_row_found'])
        self.assertEqual(self.obs['guide_via_badges'], ['In guide via Fox'])

    def test_the_badge_is_in_the_name_cell_and_nowhere_else(self):
        """It carries a group NAME, so it is variable-width. Every cell except the name cell
        is `overflow: hidden; white-space: nowrap` over a track sized without regard to a
        group's name, so a long name renders there clipped mid-word with no ellipsis - a
        defect jsdom computes no layout for and therefore cannot fail on. `.a-namecell` is
        the flex row that already holds DUP, KEPT and the why-chip and truncates only the
        name itself."""
        self.assertTrue(self.obs['guide_via_in_name_cell'])
        self.assertFalse(self.obs['guide_via_outside_name_cell'])

    def test_the_badge_opens_the_group_it_names(self):
        """dev/changelog/860. The badge's whole content is a group's name, so clicking it
        goes to that group rather than to the channel the row is about - and it is a real
        `<a href>`, which is also what stops the row's own open-the-channel handler firing
        underneath it (the delegated handler exempts `a, button, input, label`)."""
        self.assertRegex(self.obs['guide_via_href'], r'^/channel-groups/\d+$')
        self.assertIn('Fox', self.obs['guide_via_tip'])
        self.assertIn('row of its own', self.obs['guide_via_tip'])

    def test_the_account_cell_opens_the_account(self):
        """Same rule as the badge above: a provider's name on a row is an address."""
        self.assertRegex(self.obs['account_cell_href'], r'^/accounts/\d+$')

    def test_a_channel_in_no_in_guide_group_does_not_get_the_badge(self):
        """The other half of the invariant - the badge has to be ABSENT where it does not
        apply, or it says nothing at all. Test Card is in no group."""
        self.assertNotIn('In guide via Fox', self.obs['plain_row_badges'])


class PinnedNameColumnTests(_PageJs, unittest.TestCase):
    """The pinned Channel column's frozen width (dev/docs/BUGS.md 2026-08-20 09:12).

    The header and every row are separate grid containers, so a content-sized track
    resolves differently in each one; the page measures the column once and writes a
    single px value they all share. The defect was in WHAT it measured - it read the
    resolved track back, which reports the column's own min-width, so a cell whose
    content had outgrown the column measured exactly as wide as one that had not, and
    the badges in it were clipped with no way for anything to notice.
    """

    SCENARIO = 'name_col'

    def test_no_layout_engine_means_no_frozen_width(self):
        """The measurement value stays in place rather than a meaningless number being
        frozen from a DOM that computes no geometry - production behavior under jsdom,
        and the state every other scenario in the file runs in."""
        self.assertTrue(self.obs['track_unmeasured'].startswith('fit-content('),
                        self.obs['track_unmeasured'])

    def test_the_column_freezes_to_what_the_cell_actually_holds(self):
        """310px of content in a column whose min-width is 170px: the frozen value has
        to follow the content, or the cell is clipped for the life of the page."""
        self.assertEqual(self.obs['track_measured'], '310px')

    def test_the_cap_still_wins_over_a_very_wide_cell(self):
        """The cap is what stops this column pushing the table into a horizontal scroll
        (dev/changelog/414), so it outranks the measurement rather than the other way
        round."""
        self.assertEqual(self.obs['track_clamped'], '360px')


class SavedSearchTests(_PageJs, unittest.TestCase):
    """A saved search IS its URL - terms, scope fields, match mode, standing options and
    filters, in one query string (DESIGN-channel-search.md 3.1)."""

    SCENARIO = 'saved'

    def test_the_panel_lists_what_is_stored_and_badges_the_default(self):
        self.assertEqual([n.split(' ')[0] for n in self.obs['listed_names']], ['Needs', 'Duplicate'])
        self.assertEqual(self.obs['default_badges'], 1)

    def test_set_default_is_a_toggle(self):
        """Unlike the mockup: a page that could only ever be given a new opening search
        and never none has no way back to a bare /channels."""
        self.assertEqual(self.obs['default_button_labels'], ['set default', 'clear default'])

    def test_loading_one_applies_its_filters_and_its_standing_options(self):
        """The case the rule exists for: you cannot clean up duplicates while a standing
        option is hiding them, so the saved search carries `showhidden`."""
        self.assertEqual(self.obs['loaded_filters'], ['dupurl'])
        self.assertIn('showhidden', self.obs['loaded_standing'])

    def test_loading_closes_the_panel_and_names_what_is_being_shown(self):
        self.assertFalse(self.obs['panel_open_after_load'])
        self.assertEqual(self.obs['current_name_after_load'], 'Duplicate cleanup')
        self.assertEqual(self.obs['dirty_after_load'], 'none')

    def test_edited_is_derived_and_goes_away_again_when_the_edit_is_undone(self):
        """Not a `savedDirty` flag set by every handler - that is one missed call site
        away from a saved search quietly reporting itself unedited."""
        self.assertNotEqual(self.obs['dirty_after_editing'], 'none')
        self.assertEqual(self.obs['name_after_editing'], 'Duplicate cleanup')
        self.assertEqual(self.obs['dirty_after_undoing_the_edit'], 'none')

    def test_paging_through_a_saved_search_is_not_an_edit(self):
        self.assertTrue(self.obs['pager_has_next'], 'the pager fixture has no next page')
        self.assertEqual(self.obs['page_after_paging'], ['2'])
        self.assertEqual(self.obs['dirty_after_paging'], 'none')

    def test_saving_stores_the_whole_search_and_nothing_transient(self):
        self.assertIn('/api/user-prefs/channel_search_saved', self.obs['save_post_url'])
        self.assertEqual(self.obs['saved_names'],
                         ['Needs a check', 'Duplicate cleanup', 'My new search'])
        self.assertIn('showhidden', self.obs['saved_record_standing'])
        self.assertEqual(self.obs['saved_record_filters'], ['dupurl'])
        # `facets` says which counts one REQUEST asked for, not what the search is.
        self.assertFalse(self.obs['saved_record_has_facets'])

    def test_the_name_box_prefills_with_the_loaded_search(self):
        self.assertEqual(self.obs['name_box_prefill'], 'Duplicate cleanup')

    def test_the_panel_stays_open_after_saving_and_after_deleting(self):
        self.assertTrue(self.obs['panel_open_after_save'])
        self.assertTrue(self.obs['panel_open_after_delete'])

    def test_setting_a_default_moves_it_and_clearing_it_leaves_none(self):
        self.assertEqual(self.obs['defaults_after_set'], [False, False, True])
        self.assertEqual(self.obs['defaults_after_clear'], [False, False, False])

    def test_deleting_removes_the_one_that_was_clicked(self):
        self.assertEqual(self.obs['names_after_delete'], ['Duplicate cleanup', 'My new search'])

    def test_clear_all_drops_the_claim_to_be_looking_at_a_saved_search(self):
        """A bare URL means "no search stated", which is also what the route's default
        redirect answers - so the page must stop naming a search it is no longer
        showing."""
        self.assertEqual(self.obs['current_name_after_clear_all'], '')
        self.assertEqual(self.obs['dirty_after_clear_all'], 'none')


class PageSizeTests(_PageJs, unittest.TestCase):
    """The rows-per-page menu and the `search.page_size` default (dev/changelog/1043)."""

    SCENARIO = 'page_size'

    def test_with_nothing_configured_the_page_asks_for_the_engine_default(self):
        self.assertEqual(self.obs['stock_request_size'], '100')

    def test_a_configured_default_is_what_a_url_with_no_size_opens_at(self):
        self.assertEqual(self.obs['configured_request_size'], '250')

    def test_a_size_in_the_url_beats_the_configured_default(self):
        self.assertEqual(self.obs['url_request_size'], '1')

    def test_the_menu_names_an_off_menu_size_rather_than_claiming_another(self):
        self.assertEqual(self.obs['url_menu_value'], '1')
        self.assertEqual(self.obs['url_menu_options'], ['1', '100', '250', '500'])

    def test_changing_the_size_searches_again_from_page_one(self):
        self.assertEqual(self.obs['page_before_change'], '2',
                         'the scenario never reached page 2, so the reset proves nothing')
        self.assertEqual(self.obs['changed_request_size'], '250')
        self.assertEqual(self.obs['page_after_change'], '1')

    def test_changing_the_size_stores_nothing(self):
        """The stored default belongs to Settings alone; the menu is this search only."""
        self.assertEqual(self.obs['posts_on_change'], 0)

    def test_the_menu_stays_when_this_size_fits_but_a_smaller_one_would_page(self):
        self.assertFalse(self.obs['fits_has_turns'])
        self.assertTrue(self.obs['fits_has_menu'])

    def test_nothing_renders_when_every_size_fits(self):
        self.assertEqual(self.obs['small_pager_html'], '')


class ActionContextTests(_PageJs, unittest.TestCase):
    """"You came here to add channels to group X" is an ERRAND, not a filter
    (DESIGN-channel-search.md 3). It is the one piece of pre-applied state that stays
    fixed until dismissed, because the user arrived specifically to do it."""

    SCENARIO = 'context'

    def test_the_context_is_up_with_nothing_selected(self):
        """group-modal's fixedGroup mode still offers suggestions at zero selected, so
        the bar has work to do before anything is ticked."""
        self.assertTrue(self.obs['context_shown'])
        self.assertTrue(self.obs['bar_shown_at_zero_selected'])

    def test_the_group_name_is_resolved_from_the_id_through_the_catalog(self):
        """`group_name` is not part of the URL contract - a display name from a URL is
        text the page would be trusting from whoever built the link."""
        self.assertIn(self.obs['group_name_from_catalog'], self.obs['context_label'])

    def test_the_context_never_becomes_a_chip(self):
        """It travels in the URL so a reload keeps the errand, but it is not a filter:
        no chip in the well, and no `f.` parameter, so it narrows nothing."""
        self.assertNotIn('cs-chip', self.obs['well_html'])
        self.assertEqual(self.obs['add_to_group_in_search_request'],
                         [self.obs['group_id_from_catalog']])
        self.assertFalse([k for k in self.obs['search_params'] if k.startswith('f.')])

    def test_dismissing_it_leaves_the_search_alone(self):
        self.assertFalse(self.obs['context_after_dismiss'])
        self.assertNotIn('add_to_group', self.obs['address_bar_after_dismiss'])


class RuleErrandTests(_PageJs, unittest.TestCase):
    """The third action context, `rule` (DESIGN-channel-search.md §3, dev/changelog/1189):
    + New rule's `rule=new` and a rule's Edit search's `rule=<id>`, each as the server
    resolved it. Like the other two it narrows nothing, rides the URL until dismissed, and is
    dropped when the server did not resolve it."""

    SCENARIO = 'rule_errand'

    def test_the_page_booted_without_throwing(self):
        # The two errands end in a navigation jsdom cannot perform; everything before it
        # and every other state must be clean.
        for name in ('plain', 'channel_grain', 'new_mode', 'edit_mode', 'dismissed', 'stale'):
            self.assertEqual(self.obs[name]['errors'], [], name)

    def test_with_no_errand_create_rule_is_offered_in_both_places_on_programs_only(self):
        plain = self.obs['plain']
        self.assertFalse(plain['bar_shown'])
        self.assertTrue(plain['mkrule_shown'])
        self.assertFalse(plain['mkrule_primary'])
        self.assertTrue(plain['saved_menu_offers_create'])
        self.assertEqual(plain['rule_in_request'], [])
        self.assertFalse(self.obs['channel_grain']['mkrule_shown'],
                         'a rule records showings, and a channel has no start time')

    def test_new_rule_says_what_to_do_and_makes_create_rule_the_primary(self):
        new = self.obs['new_mode']
        self.assertTrue(new['bar_shown'])
        self.assertIn('New auto-record rule.', new['label'])
        self.assertIn('Create rule from this search', new['label'])
        self.assertFalse(new['save_shown'])
        self.assertTrue(new['mkrule_shown'])
        self.assertTrue(new['mkrule_primary'])
        self.assertEqual(new['rule_in_request'], ['new'])
        self.assertIn('rule=new', new['address_bar'])
        self.assertIn('Stop making a rule', new['dismiss_tip'])

    def test_a_rule_made_from_new_rule_opens_its_page_with_the_outcome(self):
        new = self.obs['new_mode']
        self.assertEqual(new['dialog_title'], 'Create rule from this search')
        self.assertIn('grain=airings', new['created_search'])
        self.assertTrue(new['navigated'])
        self.assertEqual(new['pending_toast']['message'], 'Rule saved. 1 scheduled.')

    def test_edit_search_names_the_rule_and_offers_only_save_to_rule(self):
        edit = self.obs['edit_mode']
        self.assertTrue(edit['bar_shown'])
        self.assertIn('Editing the search for rule Cup Series.', edit['label'])
        self.assertTrue(edit['save_shown'])
        self.assertFalse(edit['mkrule_shown'], 'a second rule is not what this errand is for')
        self.assertFalse(edit['saved_menu_offers_create'])
        self.assertEqual(edit['rule_in_request'], ['7'])
        self.assertIn('keeps the search it has', edit['dismiss_tip'])

    def test_save_to_rule_sends_only_the_search_and_ends_on_the_rule_page(self):
        """The settings stay as they are - the PUT carries `search` alone, and the server's
        clean_search() drops the page-only parts, the errand included."""
        put = self.obs['edit_mode']['put']
        self.assertEqual(put['url'], '/api/auto-rules/7')
        self.assertEqual(list(put['body']), ['search'])
        self.assertIn('q=Cup', put['body']['search'])
        self.assertIn('grain=airings', put['body']['search'])
        self.assertTrue(self.obs['edit_mode']['navigated'])
        self.assertEqual(self.obs['edit_mode']['pending_toast']['message'],
                         'Saved the new search to "Cup Series". 1 scheduled.')

    def test_a_search_that_leaves_recordings_behind_asks_before_it_saves(self):
        """A 409 naming the scheduled recordings the new search no longer matches opens the
        question instead of a toast, nothing navigates until it is answered, and the answer
        goes back with exactly the ids it showed (dev/changelog/1203)."""
        un = self.obs['unmatched']
        self.assertTrue(un['asked'])
        self.assertEqual(un['title'], 'Save new search')
        self.assertEqual(un['listed'], ['Cup Race - Alpha', 'Cup Race - Bravo'])
        self.assertFalse(un['navigated_before_answer'])
        self.assertEqual(un['puts_before_answer'], 1)
        self.assertEqual(un['answer'], {'action': 'cancel', 'ids': [41, 42]})
        self.assertTrue(un['navigated'])
        self.assertEqual(un['pending_toast']['message'],
                         'Saved the new search to "Cup Series". 2 scheduled recordings '
                         'cancelled. 1 scheduled.')

    def test_dismissing_takes_the_errand_out_of_the_url(self):
        gone = self.obs['dismissed']
        self.assertFalse(gone['bar_shown'])
        self.assertNotIn('rule=', gone['address_bar'])
        self.assertTrue(gone['mkrule_shown'])
        self.assertIn('The rule keeps the search it has', gone['toasts'][-1])

    def test_a_rule_the_server_did_not_resolve_is_dropped(self):
        stale = self.obs['stale']
        self.assertFalse(stale['bar_shown'])
        self.assertEqual(stale['rule_in_request'], [])
        self.assertNotIn('rule=', stale['address_bar'])


class BulkGuideActionTests(_PageJs, unittest.TestCase):
    """The bulk guide action reflects what is actually selected (dev/changelog/792).

    It used to read "+ Add selected to guide" for every selection, including one made
    entirely of channels that already had their own guide row - an offer to do nothing.
    The shipped shape: ONE action that becomes Add or Remove. On a mixed selection it adds
    the channels not yet in the guide behind a dialog that says how many it leaves alone
    (dev/changelog/2176; it disabled itself there until then). Two always-visible buttons
    were rejected.
    """

    SCENARIO = 'guide_action'

    def test_the_fixture_holds_both_kinds_of_channel(self):
        """Without one of each, every assertion below would pass against a selection
        that could never have been mixed."""
        self.assertTrue(self.obs['fixture_has_both'])

    def test_a_selection_of_channels_not_in_the_guide_offers_add(self):
        self.assertEqual(self.obs['only_not_in_guide']['label'],
                         '+ Add selected to guide (1)')
        self.assertFalse(self.obs['only_not_in_guide']['disabled'])

    def test_a_selection_already_in_the_guide_offers_remove(self):
        """Remove, not Delete: the channel keeps everything except its guide row."""
        self.assertEqual(self.obs['only_in_guide']['label'],
                         'Remove selected from guide (1)')
        self.assertFalse(self.obs['only_in_guide']['disabled'])

    def test_a_mixed_selection_still_offers_add_and_counts_what_it_will_add(self):
        """It used to disable itself with no reason on the button (dev/changelog/792); now it
        adds the channels not yet in the guide, so the count is theirs and not the whole
        selection's (dev/changelog/2176)."""
        self.assertFalse(self.obs['mixed']['disabled'])
        self.assertEqual(self.obs['mixed']['label'], '+ Add selected to guide (1)')

    def test_adding_asks_first_and_says_how_many_it_leaves_alone(self):
        """Add or Cancel (dev/changelog/2176), so nobody adds by accident while learning."""
        d = self.obs['mixed_dialog']
        self.assertTrue(d['shown'])
        self.assertEqual(d['confirm'], 'Add')
        self.assertIn('Add 1 channel to your guide.', d['text'])
        self.assertIn('1 channel already in your guide is left as it is', d['text'])
        self.assertEqual(d['posts_before_answer'], 0, 'nothing is added until Add is pressed')

    def test_cancel_adds_nothing_and_add_posts_only_the_channel_not_in_the_guide(self):
        self.assertEqual(self.obs['mixed_after_cancel'], 0)
        self.assertEqual(self.obs['mixed_after_add'], 1)

    def test_no_note_element_is_left_on_the_bar_for_the_old_mixed_message(self):
        self.assertFalse(self.obs['mixed']['note_element'])

    def test_the_bar_does_not_say_group_rows_are_not_selectable(self):
        """Off the bar (dev/changelog/2176); a group row's own tooltip still says it. The
        selection is made with group rows on screen, so the old sentence would be there."""
        self.assertGreater(self.obs['group_rows_on_screen'], 0)
        self.assertEqual(self.obs['mixed']['bar_note'], '')
        self.assertEqual(self.obs['only_not_in_guide']['bar_note'], '')

    def test_the_note_is_empty_in_every_state(self):
        """Server-rendered initial state must equal the "nothing active" state."""
        self.assertEqual(self.obs['nothing_selected']['bar_note'], '')
        self.assertFalse(self.obs['nothing_selected']['disabled'])

    def test_removing_posts_the_whole_selection_in_one_request(self):
        """Unlike adding, removal asks no per-channel question, so a request per channel
        would buy nothing and cost a transaction and a hide recompute each."""
        self.assertIn('/api/guide/channels/remove', self.obs['remove_post_url'])
        self.assertEqual(self.obs['remove_post_count'], 1)
        self.assertEqual(len(self.obs['remove_post_body']['channel_ids']), 1)
        self.assertTrue(any('removed from your guide' in t
                            for t in self.obs['toasts_after_remove']))

    def test_the_selection_survives_a_bulk_remove(self):
        """The rows stay ticked and the button flips back to Add, so undoing an
        accidental bulk remove is one click."""
        self.assertTrue(self.obs['selection_survives_remove'])

    def test_adding_to_the_guide_leads_the_bar(self):
        """A first-time user ticked a channel to put it in the guide and found the
        highlighted button was "+ Group selected" (dev/changelog/1290). The guide action is
        first and is the bar's one primary while it adds."""
        self.assertEqual(self.obs['bar_button_order'][0], 'sel-add')
        self.assertEqual(self.obs['only_not_in_guide']['primaries'], ['sel-add'])

    def test_remove_is_not_drawn_as_the_lead_and_a_mixed_add_is(self):
        """Primary styling says "this is what you came for", which a removal is not; a mixed
        selection adds, so it leads like any other add."""
        self.assertEqual(self.obs['only_in_guide']['primaries'], [])
        self.assertEqual(self.obs['mixed']['primaries'], ['sel-add'])

    def test_no_row_carries_a_guide_control_at_this_width(self):
        """dev/changelog/860: the checkbox plus this bar is the ONE path to the guide from
        the desktop list. A channel row's "+ Add to Guide" was the widest thing on the row
        and stood next to a checkbox that already did the same job through the bar; a group
        row's was worse than redundant, because whether a group can fill a guide row depends
        on its participation switches and its format lock. Group rows have to actually be on
        screen for the second count to mean anything."""
        self.assertEqual(self.obs['row_guide_controls'], 0)
        self.assertEqual(self.obs['group_guide_controls'], 0)
        self.assertGreater(self.obs['group_rows_on_screen'], 0)


class SuggestionCountTests(_PageJs, unittest.TestCase):
    """The number beside the typed text in the suggestion menu (dev/docs/BUGS.md
    2026-10-26 @ 08:13:13 am ET).

    It was the last finished search's total, so right after typing it was the previous
    search's - a tester typed "euronews" and read "e.. 925", every channel, as the count of
    matches. It shows only once the search for exactly that text has answered."""

    SCENARIO = 'suggestion_count'

    def test_no_number_is_shown_before_the_text_is_searched(self):
        self.assertNotEqual(self.obs['total_before'], '')
        self.assertEqual(self.obs['hint_before_answer'], '')

    def test_the_answer_for_that_text_is_shown_once_it_lands(self):
        self.assertEqual(self.obs['hint_after_answer'], '0')

    def test_the_page_raised_no_errors(self):
        self.assertEqual(self.obs['errors'], [])


class MobilePageTests(_PageJs, unittest.TestCase):
    """The SAME page at 375, which is the whole point: one template, one module, one
    state model, and only the drawing differs. Approved design:
    dev/mockups/22-channel-search-mobile.html (dev/changelog/392-394).

    jsdom computes no layout, so nothing here is geometric - the harness's matchMedia
    stub decides which RENDERING runs, never how anything measures."""

    SCENARIO = 'mobile'

    def test_the_rail_is_not_built_at_all(self):
        """Not display:none'd: on a phone the rail and + Filter are the same thing, so
        a populated-but-hidden rail would be a second, invisible copy of every filter
        control sitting in the accessibility tree."""
        self.assertEqual(self.obs['rail_html'], '')

    def test_the_list_is_cards_and_not_table_rows(self):
        self.assertEqual(self.obs['table_rows'], 0)
        self.assertGreater(self.obs['card_count'], 0)

    def test_the_chip_row_carries_every_entry_point(self):
        """The chip row REPLACES the toolbar at this width - Filters, Search in,
        Sort and Saved are all in it, because two live copies of one control is how
        the two come to disagree."""
        self.assertEqual(self.obs['chips'], ['scope', 'sort', 'saved'])

    def test_the_scope_chip_names_the_field_not_a_bare_count(self):
        """"Searching in 1" left a first-time user asking one what (dev/changelog/1276)."""
        self.assertEqual('Search in: Channel name', self.obs['scope_chip_text'].strip())

    def test_the_sort_chip_names_the_field_and_the_direction(self):
        """The sortable column headers go away with the table, so this chip is the
        only thing left saying what the list is ordered by (DESIGN.md 9.4)."""
        self.assertIn('Sort:', self.obs['sort_chip_text'])
        # The channel grain's default sort, which is `name` -> "Channel"
        # (dev/changelog/699). The chip names whatever the list is actually ordered by.
        self.assertIn('Channel', self.obs['sort_chip_text'])

    def test_every_card_value_carries_a_label(self):
        """Round 3's whole reason: round 1 put five values on one unlabeled mono line
        and it was impossible to tell which was which. Every value sits on two fixed
        tracks now, so the labels line up down the list."""
        labels, values = self.obs['first_card_label_value_pairs']
        self.assertEqual(labels, values)
        self.assertGreater(labels, 0)
        self.assertTrue(all(self.obs['first_card_labels']),
                        'a label track rendered empty, which is the unlabeled card again')

    def test_the_card_has_a_kebab_and_no_per_row_add_button(self):
        """Round 2: the bulk path is the checkbox plus the bottom bar whether
        the selection is one channel or fifty, and the single-channel actions moved
        behind the kebab."""
        self.assertTrue(self.obs['every_card_has_a_kebab'])
        self.assertEqual(self.obs['no_per_card_add_button'], 0)

    def test_the_selection_bar_uses_short_labels_so_all_three_stay_buttons(self):
        """The labels were what did not fit at 375, not the actions - which is why
        there is no overflow kebab here and nothing is behind a second tap."""
        for label in self.obs['sel_bar_labels']:
            self.assertLessEqual(len(label), 14, f'{label!r} is the desktop spelling')
        self.assertTrue(self.obs['body_has_selbar_class'],
                        'the fixed bar would cover the pager without this')

    def test_the_columns_button_becomes_the_fields_sheet(self):
        """One button, two things. A second button would be a control that exists at
        one width only and confuses the other."""
        self.assertIn('Fields', self.obs['cols_btn_label'])
        self.assertNotIn('Columns', self.obs['cols_btn_label'])

    def test_the_fields_sheet_offers_the_same_nine_fields_as_the_columns_picker(self):
        """One list for both widths, so the two agree about what a channel is made of
        and disagree only about how it is drawn.

        `status` is in neither list since dev/changelog/860: the badges it stood for are
        drawn unconditionally now, on the card's badge line and in the table's name cell,
        alongside DUP and KEPT which have never been switchable either."""
        self.assertEqual(len(self.obs['fields_sheet_keys']), 9)
        self.assertIn('health', self.obs['fields_sheet_keys'])
        self.assertNotIn('status', self.obs['fields_sheet_keys'])

    def test_hiding_a_field_redraws_and_does_not_re_run_the_search(self):
        """Visibility only: it changes what is DRAWN and nothing about the query, so
        the rows already in hand are redrawn. The only request is the pref write, and
        it is the CARD pref row rather than the desktop column setup - a phone and a
        desktop legitimately want different things."""
        self.assertNotIn('Health', self.obs['labels_after_hiding_health'])
        self.assertEqual(self.obs['requests_after_hiding_a_field'],
                         ['POST /api/user-prefs/channel_search_card_fields_v2'])


class MobileSheetTests(_PageJs, unittest.TestCase):
    """Every sheet, driven. A sheet here is a buildModal() panel, which style.css's own
    <=960px block turns into a bottom sheet (DESIGN.md 9.6) - there is deliberately no
    second overlay component on this page."""

    SCENARIO = 'mobile_sheets'

    def test_the_filters_sheet_is_the_rails_replacement_and_drills_two_levels(self):
        """One sheet does both jobs the desktop splits between a rail and a popover,
        and it takes the POPOVER's shape: a list of dimensions, then that dimension's
        values, with a way back. Six expanded facets in an 86vh sheet is ~1250px of
        scrolling to reach the last one."""
        self.assertIn('acct', self.obs['filters_dims'])
        self.assertIn('Filters', self.obs['filters_title'])
        self.assertTrue(self.obs['after_drill_has_back'])
        self.assertGreater(self.obs['after_drill_value_rows'], 0)
        self.assertEqual(self.obs['after_back_dims'], self.obs['filters_dims'])

    def test_the_standing_options_are_the_sheets_footer_not_a_card_of_their_own(self):
        """Round 7's rail order re-expressed: what you touch every search comes first,
        what you set once comes last. They are on the sheet's TOP level, so they are
        reachable without drilling into a dimension."""
        self.assertTrue(self.obs['filters_standing_at_top_level'])
        self.assertIn('showhidden', self.obs['filters_standing_at_top_level'])
        # A row is a provider channel, so this grain has no duplicates option.
        self.assertNotIn('showdup', self.obs['filters_standing_at_top_level'])

    def test_a_standing_option_toggled_from_the_sheet_reaches_the_url(self):
        """They live in the URL and nowhere else (DESIGN-channel-search.md 5), so a
        toggle that only moved a local flag would give the address bar and the screen
        two different result sets."""
        self.assertIn('showhidden', self.obs['standing_after_toggle'])

    def test_the_three_state_survives_into_the_sheet(self):
        """Excluding a value is what the one-tap suggestion row down here deliberately
        cannot do, so this is the only place at phone width that can say "is not"."""
        self.assertGreater(self.obs['after_drill_tri_pairs'], 0)
        self.assertTrue([k for k in self.obs['request_after_exclude'] if k.startswith('x.')],
                        'excluding from the sheet did not reach the request')

    def test_the_sheet_stays_open_while_you_pick_values(self):
        """It applies live, which is why it carries its own match count - a sheet that
        shut on every pick would make a two-value filter two round trips."""
        self.assertTrue(self.obs['sheet_still_open_after_picking'])
        self.assertTrue(self.obs['chip_count_after_exclude'])

    def test_tapping_an_open_sheets_own_chip_closes_it(self):
        """So a chip is never a no-op. A CHIP, specifically: the chip row stays above the
        sheet, so a second tap reaches it. The Filters sheet's entry point moved into the
        well in dev/changelog/811 and is in the page body, under the open sheet - a browser
        pass confirmed a tap at those coordinates reaches the sheet's own content, so that
        one closes by its X (below) rather than by a toggle that could never fire."""
        self.assertTrue(self.obs['sheet_closed_by_its_own_chip'])

    def test_the_filters_sheet_closes_by_its_own_x(self):
        self.assertTrue(self.obs['filters_sheet_closed_by_its_x'])

    def test_the_scope_sheet_carries_the_fields_and_the_match_mode(self):
        """The desktop popover's two panes split by FUNCTION rather than stacking:
        stacking would push every suggestion below the fold on each keystroke. The
        all-words/any-word segment comes with the scope because it is a property of
        the search in exactly the same way."""
        self.assertIn('name', self.obs['scope_fields'])
        self.assertIn('epg-desc', self.obs['scope_fields'])
        self.assertEqual(sorted(self.obs['scope_has_match_segment']), ['all', 'any'])
        self.assertIn('epg-desc', self.obs['fields_after_tick'])
        self.assertEqual(self.obs['match_after_any'], ['any'])

    def test_ticking_a_scope_switch_does_not_put_the_caret_back_in_the_box(self):
        """The refocus is the other half of the desktop popover's blur guard and has
        no counterpart in a sheet, which is not focus-dependent - and on a phone it
        would raise the keyboard over the sheet being used."""
        self.assertFalse(self.obs['box_focused_after_tick'])

    def test_the_sort_sheet_offers_only_the_registrys_own_keys(self):
        """Which is what keeps the four columns that look sortable and are not - Now
        airing, Status, Groups, Tags - off it for free
        (DESIGN-channel-search.md 7)."""
        for absent in ('airing', 'status', 'groups', 'tags'):
            self.assertNotIn(absent, self.obs['sort_options'])
        self.assertIn('name', self.obs['sort_options'])

    def test_re_picking_the_active_sort_field_reverses_it(self):
        """One rule for both surfaces: re-picking flips, a different field starts
        ascending, exactly as clicking a column header does."""
        self.assertEqual(self.obs['sort_after_pick'], ['category'])
        self.assertEqual(self.obs['sort_after_repick'], ['-category'])
        self.assertEqual(self.obs['sort_after_switching_field'], ['health'],
                         'a new field inherited the previous one\'s direction')

    def test_the_suggestion_menu_is_one_pane_with_a_scope_footer(self):
        """The scope pane became a sheet, so this footer is the only thing left
        linking what you are typing to what it matches."""
        self.assertTrue(self.obs['sugg_open'])
        self.assertFalse(self.obs['sugg_has_scope_pane'])
        self.assertTrue(self.obs['sugg_has_scope_footer'])

    def test_a_suggestion_row_is_one_tap_and_carries_no_three_state(self):
        """A +/- pair on every row leaves about 150px for the label at 375. Excluding
        is the -word syntax the footer teaches, or the Filters sheet, where the row is
        full width."""
        self.assertEqual(self.obs['sugg_tri_buttons'], 0)

    def test_opening_a_sheet_closes_the_suggestion_menu(self):
        """dev/changelog/394: #sugg is not a `.menu`, so nothing else closes it, and a
        sheet opening in front of it handed back a page still covered in stale
        suggestions when that sheet was dismissed."""
        self.assertFalse(self.obs['sugg_open_after_a_sheet_opened'])

    def test_the_row_sheet_holds_every_single_channel_action(self):
        self.assertIn('open-channel', self.obs['row_sheet_actions'])

    def test_the_row_sheet_note_says_what_select_does(self):
        """It described the code path ("one path rather than two"), which a first-time user
        could not parse (dev/changelog/1276)."""
        note = ' '.join(self.obs['row_sheet_note'].split())
        self.assertIn('the bar at the bottom acts on all of them', note)
        self.assertNotIn('path', note)
        self.assertTrue(set(self.obs['row_sheet_actions']) & {'add-guide', 'in-guide'})
        self.assertTrue(self.obs['row_sheet_has_test'])
        self.assertTrue(self.obs['row_sheet_has_select'])

    def test_the_sheet_is_where_the_single_channel_guide_remove_now_lives(self):
        """dev/changelog/860 took the guide control off every desktop row. The phone kebab
        is not that control - it is behind a tap, not sitting on all 136,130 rows - so it
        keeps it, and it is the last caller of the single-channel remove path. That path
        used to synthesize a form POST to /channels/<id>/toggle and reload the whole page,
        which threw away the selection and the scroll position."""
        self.assertTrue(self.obs['sheet_remove_offered'])
        self.assertIn('/api/guide/channels/remove', self.obs['sheet_remove_post_url'])
        self.assertEqual(len(self.obs['sheet_remove_post_body']['channel_ids']), 1)

    def test_selecting_from_the_row_sheet_writes_the_same_selection_as_the_checkbox(self):
        """One writer, so the card's tick, the sheet's row and the bottom bar cannot
        disagree about what is selected."""
        self.assertTrue(self.obs['card_ticked_after_selecting_in_the_sheet'])
        self.assertTrue(self.obs['row_sheet_says_deselect_now'])

class AiringGrainTests(_PageJs, unittest.TestCase):
    """The second grain, drawn (dev/changelog/414).

    The engine has answered `grain=airings` since dev/changelog/412; these assert that the
    PAGE renders it - the toggle, the airing registry's columns, the per-showing Record
    button, and what a flip does to state that cannot cross.
    """

    SCENARIO = 'airing'

    def test_the_toggle_names_both_grains_and_starts_on_channels(self):
        """The pills name the two MODES, in the approved wording: `Search Channels`
        and `Search Programs (EPG)` (dev/changelog/807). Both are title case and both carry
        a pictorial glyph, which DESIGN.md §4 otherwise forbids and now carries two
        page-scoped exceptions for - the rule governs controls that ACT, and a pill naming a
        mode is a label rather than a verb (dev/changelog/809, 810). The catalog's own `tab`
        and `label` strings are still what PROSE elsewhere on the page uses."""
        self.assertEqual(self.obs['tabs'],
                         ['📺Search Channels', '📅Search Programs (EPG)'])
        self.assertEqual(self.obs['tab_active_at_boot'], '📺Search Channels')

    def test_the_default_grain_is_absent_from_the_url(self):
        """So every link already stored against this page opens the search it named -
        the channel grain's URLs are byte-identical to what they were before `grain`
        existed."""
        self.assertTrue(self.obs['grain_absent_from_default_request'])

    def test_flipping_carries_the_text_the_scope_and_the_match_mode(self):
        """Only the RESULT SHAPE changes. Everything about what is being searched is
        shared verbatim, which is the whole reason this is a toggle on one page."""
        self.assertEqual(self.obs['grain_after_flip'], 'airings')
        self.assertEqual(self.obs['tab_active_after_flip'], '📅Search Programs (EPG)')
        self.assertEqual(self.obs['q_after_flip'], self.obs['q_before_flip'])
        self.assertTrue(self.obs['fields_after_flip'])

    def test_flipping_applies_the_target_grains_standing_defaults(self):
        """The two airings-only hiders are on by default. Arriving with them off would
        list every showing since the EPG began without ever saying so.

        The two are asserted in OPPOSITE directions because the inversion did not touch
        `grpdedup` (dev/changelog/778): it is a mode, so present still means it collapses,
        while `showpast` is a `show*` key and hides the past by being ABSENT."""
        standing = self.obs['standing_after_flip']
        self.assertNotIn('showpast', standing)
        self.assertIn('grpdedup', standing)

    def test_flipping_to_airings_lands_on_the_airing_grains_own_default_sort(self):
        """The channel grain boots on `category`, which IS a valid airing sort - so it used
        to follow the flip and `when` (soonest first, this grain's default) was unreachable
        by clicking the tab. It is not a cosmetic difference: on the production database the
        default airings page costs 1.67s sorted by category against 0.11s sorted by when,
        because only `when` can walk ix_epg_entries_start_stop and stop at 100 rows
        (dev/changelog/692)."""
        self.assertEqual(self.obs['sort_after_flip'], 'when')

    def test_a_sort_the_user_chose_still_crosses_the_flip(self):
        """The half that must NOT change: `health` means the same thing on both grains, so
        a chosen sort carries. Only a sort nobody picked gets replaced."""
        self.assertEqual(self.obs['sort_chosen_on_channels'], 'health')
        self.assertEqual(self.obs['sort_after_flip_when_chosen'], 'health')

    def test_a_sort_that_cannot_cross_is_remapped_and_the_page_says_so(self):
        """`when` orders programs and means nothing for a row that is a channel. The
        ENGINE stays strict (a cross-grain sort is still a 400); the page never generates
        one, and discloses the fallback rather than silently reordering the list."""
        # `-when`, not `when`: the flip now lands on this grain's default, so clicking the
        # When header re-picks the ACTIVE sort and flips its direction. The direction is
        # beside the point here - what matters is that the key cannot cross back.
        self.assertEqual(self.obs['sort_before_back'].lstrip('-'), 'when')
        self.assertEqual(self.obs['sort_after_back'], 'name')
        self.assertIn('sorted by', self.obs['count_line_after_back'])

    def test_a_default_sort_that_cannot_cross_is_remapped_without_a_note(self):
        """The other side of the rule above, and the reason it needed restating.

        The channel grain's default is `name` (dev/changelog/699), and no airing can be
        ordered by a channel's name - so a plain "Guide (EPG)" click now takes the same
        "cannot cross" branch that the When-sorted flip above takes. The remap is right; the
        NOTE is not. It would explain a fallback from a sort the user never picked, on every
        flip, forever. Only a sort somebody actually chose is worth a sentence.
        """
        self.assertEqual(self.obs['sort_after_flip'], 'when')
        self.assertNotIn('sorted by', self.obs['count_line_after_flip'])

    def test_the_airing_count_line_names_airings_and_the_channels_they_are_on(self):
        """Neither number on this line answered "how many channels is this on" before
        (dev/changelog/1080): the total counts showings, and the figure beside it was the
        whole library, which is the same whatever you searched for. Both halves of the fix
        are asserted - the NOUN says what was counted, and the channel count says where.

        The seeded corpus deliberately puts all three showings on one channel (its own
        comment explains why another would move every channel-grain observation here), so
        the number to look for is 1 of the library size.
        """
        line = self.obs['count_line_after_flip']
        self.assertIn('airings', line)
        self.assertNotIn('matches', line)
        self.assertIn('on 1 of ', line)
        self.assertIn('channels', line)
        # The matched count is a number on this line like every other, so it is in <strong>.
        self.assertIn('<strong>1</strong> of ', self.obs['count_html_after_flip'])

    def test_the_airing_count_line_shows_one_channel_number_not_two(self):
        """The library size is kept as the matched count's DENOMINATOR rather than sitting
        beside it as a second "N channels total". Two channel numbers in one line, meaning
        different things, is the confusion this change exists to remove."""
        self.assertNotIn('channels total', self.obs['count_line_after_flip'])

    def test_the_channel_grain_keeps_matches_and_its_own_channels_total(self):
        """The other direction, so neither assertion above can pass by the line simply
        having changed shape for everybody. A channel-grain row may be a channel or a
        group, so no single noun covers both and "matches" stays."""
        line = self.obs['count_line_after_back']
        self.assertIn('matches', line)
        self.assertIn('channels total', line)
        self.assertNotIn('airings', line)

    def test_the_channel_count_says_what_it_counted(self):
        """Counted over the rows this search shows, so the collapse options narrow it the
        same way they narrow the total. Said on the number itself: a reader who cannot find
        out what a number counts cannot explain it."""
        tip = self.obs['on_channels_tip']
        self.assertIn('rows this search shows', tip)
        self.assertIn('in your library', tip)

    def test_the_header_is_the_airing_registry_with_the_program_pinned_first(self):
        """The thing the row IS goes first and is not in the picker - Program here,
        exactly as Channel is on the other grain."""
        labels = self.obs['head_labels']
        self.assertIn('Program', labels)
        self.assertIn('When', labels)
        self.assertIn('Channel', labels)
        self.assertNotIn('Now airing', labels, 'that is a CHANNEL column')
        self.assertIn('Channel', self.obs['head_labels_after_back'])
        self.assertNotIn('Program', self.obs['head_labels_after_back'])

    def test_only_the_airing_registrys_sorts_get_a_sortable_header(self):
        """Anything not in the grain's SORTS renders unsortable rather than guessing -
        paging is server-side, so a sort that cannot be expressed in SQL cannot be
        honoured at all."""
        offered = set(self.obs['sortable_heads'])
        allowed = set(_observations()['catalog_by_grain']['airings']['sorts'])
        self.assertTrue(offered)
        self.assertTrue(offered <= allowed, f'{offered - allowed} are not airing sorts')

    def test_every_row_is_an_airing_row_carrying_a_time(self):
        self.assertTrue(self.obs['row_count'])
        self.assertTrue(self.obs['rows_are_airing_rows'])
        self.assertTrue(self.obs['first_row_has_when'])
        self.assertTrue(self.obs['first_row_title'])


    def test_a_showing_across_midnight_names_both_days(self):
        """dev/docs/BUGS.md 2026-11-02: the cell carried the start's day beside the whole time
        range, so a showing on now could read as having ended yesterday."""
        self.assertIn(' to ', self.obs['spanning_showing_day_word'])

    def test_no_label_prints_a_start_day_beside_a_whole_time_range(self):
        """The cell, its tooltip, the row sheet and the bulk modal all carried that shape, and
        only the cell is drawn by the harness."""
        with open(os.path.join(REPO, 'static', 'js', 'channel-search.js'), encoding='utf-8') as f:
            source = f.read()
        self.assertEqual(re.findall(r'dayLabel\([^\n]*\n?[^\n]*timeRange\(', source), [])
        self.assertGreaterEqual(source.count('showingDays('), 4)
    def test_the_checkbox_carries_both_ids(self):
        """The tick selects the SHOWING and carries its CHANNEL into the channel actions,
        so both ids have to be on the element (dev/changelog/1157)."""
        self.assertTrue(self.obs['checkbox_has_channel_id'])
        self.assertTrue(self.obs['checkbox_has_airing_id'])

    def test_selecting_showings_selects_their_channels_deduped(self):
        """Several showings on one channel are ONE selection. A count that reported the
        number of ROWS ticked would be the lie the count line exists to prevent."""
        n = self.obs['distinct_channels_in_rows']
        self.assertIn(f'({n})', self.obs['selected_count_text'])

    def test_schedule_selected_counts_showings_not_channels(self):
        """dev/changelog/1157: on this grain a tick selects the SHOWING. Schedule selected
        is offered only once one is ticked and counts every ticked showing, while the
        channel actions beside it keep counting distinct channels."""
        self.assertFalse(self.obs['sched_shown_before'])
        self.assertTrue(self.obs['sched_shown_after'])
        self.assertTrue(self.obs['every_airing_box_checked'])
        self.assertIn(f"({self.obs['airing_rows']})", self.obs['sched_text'])
        self.assertLess(self.obs['distinct_channels_in_rows'], self.obs['airing_rows'],
                        'the fixture must put two showings on one channel, or the two '
                        'counts cannot be told apart')

    def test_unticking_one_of_two_showings_keeps_the_channel(self):
        """The channel leaves the selection only with its last ticked showing - otherwise
        unticking one showing would silently drop the channel another tick still names."""
        self.assertTrue(self.obs['fixture_has_two_showings_on_one_channel'])
        n = self.obs['distinct_channels_in_rows']
        self.assertIn(f'({n})', self.obs['group_text_after_one_untick'])
        self.assertTrue(self.obs['twin_sibling_still_checked'],
                        'unticking one showing must not untick its sibling on the same channel')
        self.assertIn(f"({self.obs['airing_rows'] - 1})", self.obs['sched_text_after_one_untick'])
        self.assertIn(f'({n - 1})', self.obs['group_text_after_all_unticked'])

    def test_schedule_selected_hands_the_modal_one_item_per_showing(self):
        items = self.obs['bulk_items']
        self.assertIsNotNone(items, 'Schedule selected did not open the bulk modal')
        self.assertEqual(len(items), self.obs['airing_rows'])
        self.assertEqual(len({i['epg_id'] for i in items}), len(items))
        self.assertTrue(all('group_id' in i for i in items))
        self.assertEqual(self.obs['bulk_urls'],
                         ['/api/recordings/bulk-preview', '/api/recordings/bulk-schedule'])

    def test_the_record_button_is_per_showing_and_draws_every_state(self):
        """The same channel can have one showing scheduled and one neither, so a button
        reading a channel-level flag would say the same wrong thing on all its rows."""
        states = self.obs['record_states']
        buttons = self.obs['record_buttons']
        self.assertIn('scheduled', states)
        self.assertIn('past', states)
        labels = [b['label'] for b in buttons]
        self.assertIn('Record', labels)
        self.assertIn('Edit recording', labels)
        self.assertIn('Ended', labels)
        ended = next(b for b in buttons if b['label'] == 'Ended')
        self.assertTrue(ended['disabled'],
                        'an ended showing must be a disabled control that says why, not an '
                        'enabled one that fails on click')

    def test_the_record_click_fetches_its_context_rather_than_using_the_masked_row(self):
        """The row payload masks the stream URL and carries no profile or group id, so
        the modal is opened from a per-click fetch - never from the search response. A
        masked URL reaching the modal would schedule a recording of a URL that does not
        exist."""
        self.assertTrue(self.obs['record_click_fetched_context'])
        self.assertEqual(self.obs['record_click_opened_modal'], 1)
        self.assertTrue(self.obs['record_modal_got_raw_url'])


class WhenDimensionTests(_PageJs, unittest.TestCase):
    """`when`: three fixed values from the catalog, two the page spells itself."""

    SCENARIO = 'when'

    def test_the_grain_is_read_from_the_url(self):
        self.assertEqual(self.obs['grain_from_url'], 'airings')

    def test_the_rail_leads_with_the_dimension_that_exists_only_on_this_grain(self):
        """A dimension that exists only on the grain you just entered is the reason you
        entered it, so it leads rather than trailing (mockup 25, P9)."""
        self.assertEqual(self.obs['rail_first_facet'], 'when')
        self.assertEqual(self.obs['rail_facets'],
                         _observations()['catalog_by_grain']['airings']['dimensions'][:len(
                             self.obs['rail_facets'])])

    def test_the_three_fixed_values_come_from_the_catalog(self):
        """The page must not re-type a registry. The two parametrized values are
        deliberately absent from the catalog - there are infinitely many of them."""
        served = [w['value'] for w in _observations()['catalog_when_values']]
        self.assertEqual(self.obs['when_values'][:len(served)], served)

    def test_both_fill_in_controls_are_drawn_and_start_inactive(self):
        """Until a control holds a value its row counts n/a and cannot be included or
        excluded - an empty control is not a window."""
        self.assertEqual(self.obs['when_fill_controls'], 2)
        self.assertTrue(self.obs['rel_row_off_before_typing'])

    def test_typing_a_number_spells_one_next_value(self):
        self.assertEqual(self.obs['when_after_rel'], ['next:3:hours'])

    def test_the_number_box_keeps_the_caret_across_the_rail_rebuild(self):
        """Applying a filter rewrites the whole rail, and this control is inside it. Without
        the focus restore the box loses the caret after ONE digit, which makes any window
        of more than nine units unreachable."""
        self.assertTrue(self.obs['rel_box_kept_focus'])
        self.assertEqual(self.obs['rel_box_value_after_apply'], '3')

    def test_retyping_replaces_the_window_rather_than_adding_a_second(self):
        """There is one "Next ..." window. Leaving the old one behind would mean typing a
        new number silently widened the filter instead of changing it."""
        self.assertEqual(self.obs['when_after_retype'], ['next:5:hours'])

    def test_digits_typed_with_a_pause_between_them_land_in_order(self):
        """A rebuilt number box takes the caret at its FRONT and Chrome will not let it be
        moved, so digits typed across an apply landed backwards: "36" became "63"
        (dev/changelog/414, dev/docs/BUGS.md 2026-07-31 09:52 PM) and later "24" became "42"
        on Program length. jsdom cannot see a caret, so what is asserted is the guarantee: the
        rail is not redrawn under the focused box, which stays the same node holding both
        digits, and it catches up once focus leaves (dev/docs/BUGS.md 2026-10-13 06:48 PM)."""
        self.assertTrue(self.obs['caret_box_same_node'])
        self.assertTrue(self.obs['caret_box_still_focused'])
        self.assertEqual(self.obs['caret_box_value'], '12')
        self.assertEqual(self.obs['when_after_two_digits'], ['next:12:hours'])
        # Polled, never read after a flat sleep: Node runs a whole list of same-length
        # timers before a shorter timer set earlier (dev/docs/BUGS.md 2026-11-10).
        self.assertNotIn(self.obs.get('caret_redraw_waited_ms'), (None, -1))
        self.assertTrue(self.obs['caret_box_redrawn_after_blur'])

    def test_a_filter_the_other_grain_cannot_express_is_parked_not_dropped(self):
        """It leaves the REQUEST but stays on SCREEN, struck through. Hiding it while the
        URL still carried it is the silent behavior this project forbids; dropping it is
        the defect found in round 1."""
        self.assertEqual(self.obs['when_sent_on_channels'], [])
        self.assertTrue(self.obs['parked_chip_visible'])
        self.assertIn('When', self.obs['parked_chip_text'])

    def test_parking_is_not_announced_because_it_is_visible(self):
        """A state you can see does not have to be narrated, and two toasts on every flip
        is a lot of talking about something you did on purpose (round 4)."""
        self.assertEqual([t for t in self.obs['no_toast_on_flip'] if 'Switched' in t], [])

    def test_flipping_back_restores_both_the_chip_and_its_control(self):
        """Restoring only the chip would leave a filter you can see and cannot edit."""
        self.assertEqual(self.obs['when_after_flip_back'], ['next:5:hours'])
        self.assertTrue(self.obs['parked_chip_gone'])
        self.assertEqual(self.obs['rel_control_value'], '5')


class DayTimeDimensionTests(_PageJs, unittest.TestCase):
    """`dow` and `tod` (dev/changelog/1187): a week from the catalog, a clock range the page
    spells itself, and the caret kept in every fill-in box across the rail's rebuild."""

    SCENARIO = 'day_time'

    def test_both_cards_follow_when_on_the_airing_rail(self):
        self.assertEqual(self.obs['rail_facets'][:4], ['when', 'tod', 'dow', 'duration'])

    def test_the_whole_week_shows_monday_first_with_no_find_box(self):
        """Seven values is one past the rail's cutoff of six, which would put Sunday behind
        "Show all 7" and add a find box for seven words."""
        served = [d['value'] for d in _observations()['catalog_dow_values']]
        self.assertEqual(self.obs['dow_values'], served)
        self.assertEqual(self.obs['dow_labels'][-2:], ['Saturday', 'Sunday'])
        self.assertFalse(self.obs['dow_has_find_box'])
        self.assertFalse(self.obs['dow_has_show_all'])

    def test_picking_days_sends_each_and_excluding_one_sends_it_apart(self):
        self.assertEqual(self.obs['dow_after_picking'], ['sat', 'sun'])
        self.assertEqual(self.obs['dow_excluded'], ['mon'])
        self.assertTrue(any('Saturday' in t for t in self.obs['chip_texts']),
                        self.obs['chip_texts'])

    def test_a_range_in_the_url_comes_back_into_its_boxes(self):
        """Restoring only the chip would leave a filter you can see and cannot edit."""
        self.assertEqual(self.obs['tod_hydrated'], {'from': '18:00', 'to': '23:59'})
        self.assertEqual(self.obs['tod_sent_at_boot'], ['tod:18:00..23:59'])
        self.assertTrue(self.obs['tod_fill_on'])
        self.assertEqual(self.obs['tod_value_rows'], ['tod:18:00..23:59'])

    def test_the_range_reads_in_the_display_clock_format(self):
        self.assertEqual(self.obs['tod_fill_label'], '6:00 PM to 11:59 PM')
        self.assertEqual(self.obs['tod_label_after_retype'], '6:00 PM to 2:00 AM')
        self.assertIn('Time of day is 6:00 PM to 11:59 PM', self.obs['chip_texts'][0])

    def test_retyping_an_end_replaces_the_one_range(self):
        self.assertEqual(self.obs['tod_after_retype'], ['tod:18:00..02:00'])

    def test_an_excluded_range_stays_excluded_when_retyped(self):
        self.assertEqual(self.obs['tod_excluded_after_retype'],
                         {'inc': [], 'exc': ['tod:19:30..02:00']})

    def test_one_end_alone_is_a_range_and_neither_is_none(self):
        self.assertEqual(self.obs['tod_one_end'], ['tod:..02:00'])
        self.assertEqual(self.obs['tod_none'], [])

    def test_the_rail_is_not_redrawn_under_a_focused_time_box(self):
        """Nothing can put a multi-field box back: focus() on a new one lands on its first
        field, so the minutes being typed went into the hour, and a box still being filled
        holds '' and was redrawn empty. jsdom has no fields to see that with, so what is
        asserted is the cause - the box is the SAME node after an apply lands - and that
        the rail catches up once focus leaves it (dev/docs/BUGS.md 2026-10-13 03:38 PM)."""
        self.assertTrue(self.obs['tod_box_kept_focus'])
        self.assertTrue(self.obs['tod_box_same_node_while_focused'])
        self.assertTrue(self.obs['tod_box_redrawn_after_blur'])

    def test_the_program_length_box_keeps_the_caret_too(self):
        """dev/docs/BUGS.md 2026-10-13 03:38 PM: the rail restored the caret for `when`'s two boxes
        only, so Program length's dropped focus after one digit and "180" was unreachable
        by typing."""
        self.assertEqual(self.obs['dur_sent'], ['dur:120..'])
        self.assertTrue(self.obs['dur_box_kept_focus'])

    def test_a_press_that_leaves_the_time_box_still_lands(self):
        """Leaving the box is usually a press on the next thing, and mousedown moves focus
        before mouseup: a redraw at the focusout detached the pressed button and swallowed
        its click, so picking Friday right after typing a time did nothing
        (dev/docs/BUGS.md 2026-10-13 03:38 PM)."""
        self.assertTrue(self.obs['press_deferred'])
        self.assertTrue(self.obs['pressed_button_still_attached'])
        self.assertEqual(self.obs['dow_after_press'], ['sat', 'sun', 'fri'])

    def test_a_range_taken_off_the_search_reads_not_counted_rather_than_zero(self):
        """Its row and boxes stay, ready to put back, but the engine counts a typed value only
        while it is filtering - so a "0" there was a number nobody could explain
        (dev/docs/BUGS.md 2026-10-13 03:38 PM)."""
        self.assertEqual(self.obs['tod_before_chip_removed'], ['tod:18:00..'])
        self.assertEqual(self.obs['tod_sent_after_chip_removed'], [])
        self.assertIsNotNone(self.obs['tod_count_after_removed'])
        self.assertTrue(self.obs['tod_count_after_removed']['uncounted'])
        self.assertFalse(self.obs['tod_count_after_removed']['zero'])

    def test_the_pill_popover_keeps_its_box_when_the_first_chip_appears(self):
        """Opened from the well's pill with nothing set, the first digit made the first chip,
        the pill moved after it with the popover inside, and the move blurred the box - the
        second digit went nowhere. Found by the browser pass on the popover's new typed boxes
        (dev/changelog/1187)."""
        self.assertEqual(self.obs['pill_pop_first_chip'], ['dur:120..'])
        self.assertTrue(self.obs['pill_pop_kept_focus'])
        self.assertEqual(self.obs['pill_pop_two_digits'], ['dur:1440..'])
        self.assertNotIn(self.obs.get('pill_move_waited_ms'), (None, -1))
        self.assertTrue(self.obs['pill_after_chips'])
        self.assertEqual(self.obs['pill_pop_errors'], [])

    def test_the_filter_popover_can_set_a_typed_value(self):
        """It offered Program length with no box to type into and said "no value matches
        that" (dev/docs/BUGS.md 2026-10-13 03:38 PM); Time of day would have inherited the
        same."""
        self.assertEqual(self.obs['pop_duration_boxes'], ['min', 'max', 'unit'])
        self.assertFalse(self.obs['pop_duration_says_none'])
        self.assertEqual(self.obs['pop_duration_sent'], ['dur:240..'])
        self.assertTrue(self.obs['pop_still_open'])

    def test_the_filters_sheet_carries_both_at_phone_width(self):
        self.assertIn('dow', self.obs['sheet_dims'])
        self.assertIn('tod', self.obs['sheet_dims'])
        self.assertEqual(self.obs['sheet_dow_rows'], 7)
        self.assertFalse(self.obs['sheet_dow_find_box'])
        self.assertEqual(self.obs['sheet_tod_boxes'], ['from', 'to'])
        self.assertEqual(self.obs['sheet_tod_sent'], ['tod:..09:00'])

    def test_facets_left_out_on_purpose_say_why_once_and_on_each_dash(self):
        """Under One row per channel the showing's own day, time, length, When and tags are
        not counted, because each count would disagree with its own list. A column of bare
        `--` would be a number withheld for no stated reason (dev/docs/BUGS.md 2026-10-13
        03:38 PM)."""
        self.assertEqual(self.obs['served_uncounted'], ['dow', 'duration', 'mark', 'tag', 'tod', 'when'])
        self.assertEqual(len(self.obs['uncounted_notes']), 1, self.obs['uncounted_notes'])
        note = self.obs['uncounted_notes'][0]
        self.assertIn('Day of week', note)
        self.assertIn('One row per channel', note)
        self.assertIn('One row per channel', self.obs['uncounted_dow_tip'] or '')
        self.assertTrue(self.obs['uncounted_acct_still_counted'])

    def test_nothing_threw(self):
        self.assertEqual(self.obs['errors'], [])
        self.assertEqual(self.obs['mobile_errors'], [])
        self.assertEqual(self.obs['uncounted_errors'], [])


class CountsSplitTests(_PageJs, unittest.TestCase):
    """The airing grain's row/counts split (dev/changelog/598): rows must never wait on
    the standing-breakdown total, and nothing on the page may claim a wrong number - a
    fabricated zero, "No matches", "Page 1 of 1" - while the real one is still pending.

    `holdCounts` parks the trailing `GET /api/channels/search/counts` request alone, so
    the pending window is an observable state here rather than something that exists for
    one microtask under the harness's synchronous stub.
    """

    SCENARIO = 'counts_split'

    def test_the_row_request_asks_to_skip_the_breakdown(self):
        self.assertTrue(self.obs['row_request_asked_to_skip_counts'])

    def test_a_separate_counts_request_is_made(self):
        self.assertTrue(self.obs['counts_request_made'])

    def test_the_counts_request_was_genuinely_held_back(self):
        """Vacuous otherwise: if nothing was actually parked, every "while pending"
        assertion below would trivially pass because counts already landed."""
        self.assertEqual(self.obs['counts_held_count'], 1)

    def test_rows_render_while_the_count_is_still_pending(self):
        self.assertGreater(self.obs['rows_shown_while_counts_pending'], 0)
        self.assertFalse(self.obs['empty_shown_while_pending'])

    def test_the_header_shows_a_real_partial_count_not_a_wrong_one(self):
        """Product Principle 1: a number the user cannot explain is worse than no number.
        The rows already on screen are a real, honest lower bound - "3+ airings" - never
        blank-as-if-nothing-loaded and never a bare "3 airings" claiming the exact total
        is already known."""
        text = self.obs['head_count_while_pending']
        self.assertIn('+', text)
        self.assertIn('airing', text)

    def test_the_pager_stays_empty_rather_than_claiming_one_page(self):
        self.assertEqual(self.obs['pager_html_while_pending'], '')

    def test_the_count_line_says_counting_rather_than_no_matches(self):
        line = self.obs['count_line_while_pending']
        self.assertNotIn('No</strong> matches', line)
        self.assertIn('counting', line)

    def test_the_in_box_count_stays_blank_rather_than_printing_zero(self):
        self.assertEqual(self.obs['in_box_count_while_pending'], '')

    def test_once_released_the_real_total_replaces_the_partial_one(self):
        self.assertNotIn('+', self.obs['head_count_after'])
        self.assertIn('airing', self.obs['head_count_after'])
        self.assertNotIn('counting', self.obs['count_line_after'])

    def test_the_channel_count_is_pending_with_the_total_and_arrives_with_it(self):
        """They come off ONE query on the server, so there is no state where one has landed
        and the other has not. While pending the line falls back to the plain library size it
        showed before this number existed - that figure is known from first paint and is not
        what was too expensive to have (dev/changelog/1080)."""
        pending = self.obs['count_line_while_pending']
        self.assertNotIn(' of </span>', pending)
        self.assertNotIn('onchans', pending)
        self.assertIn('channels total', pending)
        after = self.obs['count_line_after']
        self.assertIn('onchans', after)
        self.assertNotIn('channels total', after)


class RequestIdentityTests(_PageJs, unittest.TestCase):
    """The page tells the server which of its own requests each one is.

    An abort is invisible to a WSGI server - Werkzeug runs the handler thread to completion
    and notices the dead peer only when it writes - so during a degraded window the single
    scan slot was being spent, in full, on searches the page had already thrown away.
    Measured live with an index rebuild running: three searches 0.25s apart, and the FIRST
    one, already abandoned, returned the only complete answer while the live one 503'd
    (dev/changelog/678). `sid` plus `seq` are how the page says so out loud; the server side
    is tests/test_search_supersession.py.

    Reuses the counts-split scenario because it is the one that drives both aggregate
    endpoints as well as the rows.
    """

    SCENARIO = 'counts_split'

    def test_the_row_request_carries_the_page_id_and_its_own_sequence(self):
        self.assertTrue(self.obs['row_request_sid'])
        self.assertTrue(self.obs['row_request_seq'])

    def test_every_request_from_one_page_load_carries_the_same_id(self):
        """Two ids would read as two different pages, and neither could supersede the
        other's work."""
        self.assertTrue(self.obs['row_request_sid'], 'no request carried an id at all')
        self.assertTrue(self.obs['every_request_shares_one_sid'])

    def test_the_counts_request_reuses_the_row_requests_sequence(self):
        """Those numbers describe one specific row response, so a newer ROW request is what
        invalidates them - which is also why the server puts both on one lane. Given its own
        counter it would never be cancelled by the search that replaced it."""
        self.assertTrue(self.obs['counts_request_seq'])
        self.assertEqual(self.obs['counts_request_seq'], self.obs['row_request_seq'])
        self.assertEqual(self.obs['counts_request_sid'], self.obs['row_request_sid'])

    def test_the_facet_rail_has_its_own_sequence(self):
        """A separate lane, because rows and the rail run concurrently by design: sharing
        one counter would make each cancel the other on every keystroke."""
        self.assertTrue(self.obs['facets_request_seq'])

    def test_row_sequences_only_ever_go_up(self):
        """A seq that repeated or went backwards would either cancel nothing or cancel the
        live request instead of the dead one."""
        self.assertTrue(self.obs['row_seqs_in_order'])


class CountsSplitChannelGrainTests(_PageJs, unittest.TestCase):
    """The channel grain's own breakdown is already cheap (DESIGN-channel-search.md §10),
    so it stays bundled with the row response - the split above is airing-grain only, not
    a blanket change to how every request is shaped."""

    SCENARIO = 'counts_split_channels'

    def test_the_channel_grains_row_request_keeps_counts_inline(self):
        self.assertTrue(self.obs['row_request_did_not_skip_counts'])

    def test_no_separate_counts_request_is_made(self):
        self.assertFalse(self.obs['counts_request_made'])

    def test_the_header_count_is_the_real_total_immediately(self):
        # "N+ channels" is the PENDING wording (dev/changelog/598). "N channels + M
        # groups" is a real, complete answer that happens to contain the same character,
        # so the assertion names the pending shape rather than the character.
        self.assertNotRegex(self.obs['head_count'], r'\d\+')


class CreateLinkTests(_PageJs, unittest.TestCase):
    """The rail's + Create tag and + Create group open in a new tab, so the search on screen
    is not thrown away, and coming back re-fetches the catalog once so what was made there
    is on the rail (dev/changelog/1393). Before, each assigned location.href in this tab."""

    SCENARIO = 'create_link'

    def test_both_buttons_are_on_the_rail(self):
        self.assertEqual(self.obs['found'], {'tag': True, 'group': True})

    def test_each_opens_its_page_in_a_new_tab(self):
        self.assertEqual(self.obs['opened'], [
            {'url': self.obs['cfg']['tag'], 'target': '_blank'},
            {'url': self.obs['cfg']['group'], 'target': '_blank'}])

    def test_this_tab_stays_where_it_was(self):
        self.assertTrue(self.obs['location_kept'])
        self.assertTrue(self.obs['facet_still_open'],
                        'pressing Create must not also collapse its facet')

    def test_coming_back_refetches_the_catalog_once(self):
        self.assertEqual(self.obs['catalog_refetched'], 1)
        self.assertEqual(self.obs['catalog_refetched_again'], 1)


class NavClickTests(_PageJs, unittest.TestCase):
    """Ctrl/Cmd-click and middle-click on a result row open a new tab, on both grains.

    Guards dev/docs/BUGS.md 2026-09-16 @ 10:27:44 AM: on Search Programs the program title
    was a <span> and the row navigated by assigning location.href, so a Ctrl-click replaced
    the page, while Search Channels' name was a real link and worked (dev/changelog/996)."""

    SCENARIO = 'nav_click'

    def _check_grain(self, grain):
        o = self.obs[grain]
        self.assertTrue(o['row_found'], f'{grain}: no channel row rendered to click')
        want = [{'url': o['expected_url'], 'target': '_blank'}]
        for how in ('ctrl', 'meta', 'middle'):
            self.assertEqual(o['opened_by'].get(how), want,
                             f'{grain}: a {how}-click on the row must open the channel in a new tab')
        self.assertEqual(o['opened_by'].get('ctrl_on_checkbox'), [],
                         f'{grain}: a Ctrl-click on the checkbox is a selection, not a navigation')

    def test_the_airing_grain_row_opens_a_new_tab_on_a_modified_click(self):
        self._check_grain('airings')

    def test_the_channel_grain_row_opens_a_new_tab_on_a_modified_click(self):
        self._check_grain('channels')

    def test_the_program_title_is_a_real_link_to_what_the_row_opens(self):
        o = self.obs['airings']
        self.assertEqual(o['title_tag'], 'A')
        self.assertEqual(o['title_href'], o['expected_url'])


class AiringMobileTests(_PageJs, unittest.TestCase):
    """The airing grain at 375px: 25's rows in 22's phone arrangement."""

    SCENARIO = 'airing_mobile'

    def test_the_toggle_is_the_segmented_strip_not_the_tab_strip(self):
        """A different spelling on purpose: this page already carries a tab strip at this
        width, and that one navigates between PAGES."""
        self.assertEqual(self.obs['strip_tabs'],
                         ['📺Search Channels', '📅Search Programs (EPG)'])

    def test_the_table_becomes_cards(self):
        self.assertTrue(self.obs['cards'])
        self.assertTrue(self.obs['no_table_rows'])
        self.assertTrue(self.obs['card_title'])

    def test_the_card_has_no_record_button_only_a_kebab(self):
        """"P4 - kebab only" (round 8). The card still shows the STATE as a badge,
        because a state readable only behind a tap is not a state the list shows."""
        self.assertTrue(self.obs['card_has_no_record_button'])
        self.assertTrue(self.obs['card_kebabs'])
        self.assertTrue(self.obs['card_kebab_carries_airing'],
                        'the kebab must carry the airing id, or three showings on one '
                        'channel would open the same sheet')

    def test_the_kebab_sheet_is_about_the_showing_and_leads_with_recording_it(self):
        self.assertTrue(self.obs['sheet_opened'])
        self.assertTrue(self.obs['sheet_title'])
        rows = self.obs['sheet_rows']
        self.assertTrue(rows)
        self.assertTrue(any('showing' in r or 'recording' in r for r in rows),
                        f'no record action in the sheet: {rows}')
        self.assertTrue(any('Open channel detail' == r for r in rows))


class ResultsLoadingStateTests(_PageJs, unittest.TestCase):
    """The results area while a request is out - first paint, and a slow SAME-grain
    request. dev/docs/BUGS.md 2026-07-31 10:58 PM; the rule is
    dev/docs/DESIGN-channel-search.md 12.2."""

    SCENARIO = 'loading'

    def test_the_first_paint_is_a_spinner_and_not_a_blank_card(self):
        """Nothing has been fetched, so there is no honest list to draw. Before this the
        results area was empty until the first response, which on the airing grain is
        seconds."""
        # Two, in fact - the rows and the facet counts both go to this endpoint - but
        # the assertion is on "at least one", so a change to how the facets are fetched
        # does not make this read like a loading-state regression.
        self.assertGreaterEqual(self.obs['first_paint_held'], 1,
                                'the rows request must still be in flight for this '
                                'observation to mean anything')
        self.assertTrue(self.obs['first_paint_loading'])
        self.assertEqual(self.obs['first_paint_rows'], 0)
        self.assertIn('Loading', self.obs['first_paint_label'])

    def test_the_first_paint_does_not_claim_there_are_no_matches(self):
        """"No matches" and "0 of N" are claims about data nobody has yet."""
        self.assertFalse(self.obs['first_paint_empty_shown'])
        self.assertIn('Searching', self.obs['first_paint_count_line'])
        self.assertNotIn('No matches', self.obs['first_paint_count_line'])
        self.assertEqual(self.obs['first_paint_pager'], '')
        self.assertEqual(self.obs['first_paint_head_count'], '')

    def test_the_grain_tabs_are_drawn_before_any_rows_exist(self):
        """The spinner has to say WHICH grain is loading, and the tab strip is what says
        it - so it cannot wait for the rows the way it used to."""
        self.assertEqual(self.obs['first_paint_tabs'],
                         ['📺Search Channels', '📅Search Programs (EPG)'])

    def test_the_rows_replace_the_spinner_when_they_land(self):
        self.assertFalse(self.obs['after_release_loading'])
        self.assertGreater(self.obs['after_release_rows'], 0)

    def test_a_same_grain_request_keeps_its_rows_for_the_first_half_second(self):
        """THE FLICKER GUARD. The rows in hand are the right SHAPE - only stale - so
        blanking them on every keystroke at a 250ms debounce would be noise, not
        information. This is what proves SLOW_RESULTS_MS is not zero."""
        self.assertGreater(self.obs['slow_early_rows'], 0)
        self.assertFalse(self.obs['slow_early_loading'])

    def test_a_same_grain_request_gives_up_on_them_once_it_is_slow(self):
        """Rows 200ms behind read as a responsive page; rows four seconds behind read as
        a page that did not react, and the airing grain's unfiltered list is 4-5s.

        Polled, not sampled at a fixed moment: the state arrives on the page's own timers
        (250ms debounce + 600ms SLOW_RESULTS_MS), and a flat sleep to 900ms left 50ms of
        margin that a loaded box eats, so this failed under a sharded run while passing
        standalone (dev/changelog/724). The harness caps the poll, so "gave up late" is
        still distinguishable from "never gave up"."""
        self.assertGreaterEqual(self.obs['slow_late_waited_ms'], 0,
                                'the page never gave up on the stale rows within the cap')
        self.assertTrue(self.obs['slow_late_loading'])
        self.assertEqual(self.obs['slow_late_rows'], 0)
        self.assertIn('Searching', self.obs['slow_late_count_line'])
        self.assertEqual(self.obs['slow_late_scount'], '',
                         'the in-box match count sits where the typing happens, so a '
                         'stale number there reads as an answer to what was typed')

    def test_the_rows_come_back_when_the_slow_request_finally_answers(self):
        self.assertFalse(self.obs['slow_after_release_loading'])
        self.assertGreater(self.obs['slow_after_release_rows'], 0)


class GrainFlipLoadingTests(_PageJs, unittest.TestCase):
    """The reported defect: clicking Guide (EPG) left CHANNEL rows under AIRING column
    headers for the 4-5s the request took. dev/docs/BUGS.md 2026-07-31 10:58 PM."""

    SCENARIO = 'loading_flip'

    def test_the_page_starts_with_channel_rows_and_no_spinner(self):
        self.assertGreater(self.obs['before_rows'], 0)
        self.assertFalse(self.obs['before_loading'])
        self.assertEqual(self.obs['before_head_labels'][2], 'Channel')

    def test_the_other_grains_rows_are_gone_immediately_not_after_600ms(self):
        """Observed 20ms after the click, nowhere near SLOW_RESULTS_MS: this is the
        wrong-SHAPE case, which never goes through the timer. Rows of one grain under
        the other grain's column labels are a mismatch, not staleness."""
        self.assertEqual(self.obs['during_rows'], 0)
        self.assertTrue(self.obs['during_loading'])
        self.assertIn('airing', self.obs['during_label'])

    def test_the_header_is_already_the_airing_grains_which_is_why_it_mattered(self):
        """applyColumns() swaps the registry, the grid tracks and the header
        synchronously. That is exactly what the leftover channel rows did not match."""
        self.assertEqual(self.obs['during_head_labels'][2], 'Program')
        self.assertEqual(self.obs['during_active_tab'], '📅Search Programs (EPG)')

    def test_no_number_from_the_previous_grain_survives_the_flip(self):
        """A count, a page range or a pager about a list that is no longer on screen."""
        self.assertFalse(self.obs['during_empty_shown'])
        self.assertEqual(self.obs['during_pager'], '')
        self.assertEqual(self.obs['during_head_count'], '')
        self.assertIn('Searching', self.obs['during_count_line'])
        self.assertNotIn('channels</strong>', self.obs['during_count_line'])

    def test_the_airing_rows_replace_the_spinner_when_they_land(self):
        self.assertFalse(self.obs['after_loading'])
        self.assertGreater(self.obs['after_airing_rows'], 0)
        self.assertEqual(self.obs['after_channel_rows'], 0)


class LoadingFailureTests(_PageJs, unittest.TestCase):
    """A rows request that never answers must not leave a spinner claiming work is still
    happening - and must not claim nothing matched either."""

    SCENARIO = 'loading_fail'

    def test_the_spinner_comes_down_on_a_failure(self):
        self.assertTrue(self.obs['loading_before_reject'])
        self.assertFalse(self.obs['loading_after_reject'])

    def test_the_empty_state_names_the_failure_instead_of_claiming_no_matches(self):
        """A grain flip DISCARDS its rows, so there is nothing to put back - and "No
        airings match this search" would be a claim about data nobody has."""
        self.assertEqual(self.obs['rows_after_reject'], 0)
        self.assertTrue(self.obs['empty_shown'])
        self.assertIn('could not be run', self.obs['empty_text'])
        self.assertIn('the engine said no', self.obs['empty_text'])
        self.assertNotIn('match this search', self.obs['empty_text'])

    def test_it_is_said_out_loud_as_well(self):
        self.assertTrue(any('the engine said no' in t for t in self.obs['toasts']))


class SupersededRequestTests(_PageJs, unittest.TestCase):
    """A keystroke that supersedes an in-flight search must CANCEL it, not merely ignore
    its answer.

    dev/docs/BUGS.md 2026-07-31 10:03 PM - the sequence guard drops the stale response while the
    request behind it runs to completion, and during a sync every search is an unindexed
    scan of 1.9M rows. Ten of those at once pegged both cores for 16 minutes and
    exhausted the connection pool, whose casualty was the sync itself.

    Scope, so a green run is not read as more than it is: this proves the browser calls
    the request off. It does not - and cannot - prove the server stops scanning, because
    Werkzeug runs the handler thread to completion regardless. Bounding that is a
    separate change (dev/changelog/417)."""

    SCENARIO = 'superseded'

    def _rows(self):
        return [r for r in self.obs['requests'] if r['kind'] == 'rows']

    def _facets(self):
        return [r for r in self.obs['requests'] if r['kind'] == 'facets']

    def test_three_generations_really_were_in_flight_at_once(self):
        """Without this the rest is vacuous: aborting nothing also aborts nothing
        wrongly. Two typed queries on top of the first paint, rows and facets each."""
        self.assertEqual(len(self._rows()), 3)
        self.assertEqual(len(self._facets()), 3)
        self.assertEqual([r['q'] for r in self._rows()], ['', 'sup', 'supe'])

    def test_every_search_request_carries_a_signal(self):
        """Both call sites, not just the rows one - the facet request runs the same scan
        once per dimension, so it is the costlier half of each pair."""
        self.assertTrue(all(r['has_signal'] for r in self.obs['requests']),
                        self.obs['requests'])

    def test_the_superseded_rows_requests_were_aborted(self):
        self.assertEqual([r['aborted'] for r in self._rows()], [True, True, False])

    def test_the_superseded_facet_requests_were_aborted(self):
        self.assertEqual([r['aborted'] for r in self._facets()], [True, True, False])

    def test_the_request_the_user_is_waiting_on_is_left_alone(self):
        """The newest generation is still parked and still wanted. A companion to the two
        above rather than an independent guard - it also passes when nothing aborts at
        all, and what it really rules out is an over-eager abort that cancels the request
        it just issued."""
        self.assertFalse(self._rows()[-1]['aborted'])
        self.assertFalse(self._facets()[-1]['aborted'])
        self.assertTrue(self.obs['loading'])

    def test_a_cancelled_request_is_not_reported_as_a_failure(self):
        """Characterization, not a regression guard: the seq guard already swallowed
        this before the abort existed. It is here so that a future editor who reorders
        the abort ahead of the sequence bump - which WOULD toast - is told about it."""
        self.assertEqual(self.obs['toasts'], [])
        self.assertFalse(self.obs['empty_shown'])
        self.assertEqual(self.obs['errors'], [])


class SearchReadinessNoticeTests(_PageJs, unittest.TestCase):
    """The PROACTIVE degraded-search notice: search is slow right now, said before the user
    types rather than after a slow request comes back.

    dev/changelog/427. The reactive half - the `unindexed` badge on the results meta line -
    shipped with dev/changelog/418 and stays; this is the standing condition above the
    results, fed by the /api/nav-status poll so it appears and clears across a sync's
    lifetime on its own.

    jsdom computes no layout, so nothing here speaks to the 375px arrangement; that needed a
    browser and was checked separately."""

    SCENARIO = 'readiness'

    def test_the_hook_is_registered(self):
        """base.html's poll calls window.__applySearchReadiness behind a truthiness check,
        so a page that never registers it degrades to silence rather than to an error - the
        exact failure mode nothing else here would catch."""
        self.assertTrue(self.obs['hook_registered'])

    def test_served_hidden_and_left_hidden_until_told_otherwise(self):
        """CLAUDE.md §Frontend rendering: the server-rendered state must equal the
        nothing-active state. JS may turn the notice on; it must never be what turns it off."""
        self.assertTrue(self.obs['hidden_before_any_payload'])

    def test_a_healthy_payload_shows_nothing(self):
        self.assertTrue(self.obs['hidden_when_ready'])

    def test_a_degraded_payload_raises_the_notice(self):
        self.assertTrue(self.obs['shown_when_degraded'])

    def test_the_notice_carries_the_engines_own_reason(self):
        """One speller. The server sentence is shown verbatim rather than re-worded here -
        tests/test_search_readiness_notice.py guards the other end of that."""
        html = self.obs['degraded_html']
        self.assertIn('the programs search index is stale', html)
        self.assertIn('complete and correct', html,
                      'the rows a degraded search returns are still correct and must say so')

    def test_it_clears_itself_when_readiness_comes_back(self):
        """The reason it can piggyback the poll at all: no reload, no user action."""
        self.assertTrue(self.obs['hidden_after_flip_back'])

    def test_a_channel_only_search_is_not_warned_about_the_program_index(self):
        """Mirrors channel_search._index_names(). Warning about an index the current field
        set never touches is the false alarm that teaches people to ignore the notice.

        Since dev/changelog/860 the channel grain's DEFAULT scope is the channel's name
        alone, so this is the state the page opens in - a stale programs index has to be
        silent here, and only start speaking when a program field is switched on."""
        self.assertTrue(self.obs['found_epg_switch'])
        self.assertEqual(self.obs['fields_at_default'], ['name'])
        self.assertTrue(self.obs['hidden_for_default_channel_scope'],
                        'the default channel scope touches no program index')
        self.assertEqual(self.obs['fields_after_tick'], ['name', 'epg-title'])
        self.assertTrue(self.obs['shown_with_a_program_field'])
        self.assertEqual(self.obs['fields_after_untick'], ['name'])
        self.assertTrue(self.obs['hidden_for_channels_only_search'])

    def test_turning_a_program_field_back_on_warns_without_waiting_for_a_poll(self):
        """No nav-status response happens between these two states - only the field change.
        Re-rendering on poll alone would leave the page silent until the next tick."""
        self.assertTrue(self.obs['shown_again_after_reticking'])

    def test_a_bad_channels_index_warns_whatever_is_being_searched(self):
        self.assertTrue(self.obs['shown_when_channels_index_bad'])

    def test_the_unindexed_badge_region_is_untouched(self):
        """Two regions, two triggers, one updater each. The badge belongs to renderCount()
        and reports on a response that already returned; nothing here may write it."""
        self.assertNotIn('cs-degraded', self.obs['count_html'])
        self.assertNotIn('running without their index', self.obs['count_html'])

    def test_nothing_was_toasted(self):
        """A standing condition is not an event, and 8 syncs a day would be 8 toasts."""
        self.assertEqual(self.obs['toasts'], [])


class ReadinessRebuildTests(_PageJs, unittest.TestCase):
    """The notice's Rebuild now button (dev/changelog/1430). jsdom computes no layout, so this
    speaks to what the button does and when it is there, never how the bar arranges it."""

    SCENARIO = 'readiness_rebuild'

    def test_an_unusable_index_offers_the_rebuild(self):
        self.assertEqual(self.obs['offered_text'], 'Rebuild now')

    def test_a_poll_with_nothing_new_leaves_the_button_in_place(self):
        """Replacing it between press and release would lose the click."""
        self.assertTrue(self.obs['same_node_after_an_identical_poll'])

    def test_a_click_posts_once_and_disables_it(self):
        self.assertEqual(self.obs['posts_on_click'], 1)
        self.assertTrue(self.obs['disabled_while_asking'])
        self.assertEqual(self.obs['text_while_asking'], 'Rebuilding...')
        self.assertEqual(self.obs['posts_total'], 1)

    def test_a_poll_mid_request_does_not_hand_it_back(self):
        self.assertTrue(self.obs['still_disabled_after_a_poll_mid_request'])

    def test_success_is_toasted_and_holds_until_the_next_poll(self):
        self.assertEqual(self.obs['toast_after_success'],
                         ['Rebuilding the search indexes - this can take a couple of minutes.'])
        self.assertTrue(self.obs['disabled_until_the_next_poll'])

    def test_while_refused_the_reason_shows_instead_of_the_button(self):
        self.assertIsNone(self.obs['button_while_refused'])
        self.assertIn('already running', self.obs['bar_while_refused'])

    def test_it_goes_away_with_the_notice_and_returns_with_it(self):
        self.assertTrue(self.obs['hidden_once_ready'])
        self.assertTrue(self.obs['offered_again_on_a_later_stale'])

    def test_the_next_poll_frees_a_button_whose_rebuild_ended_early(self):
        self.assertTrue(self.obs['freed_by_the_next_poll'])

    def test_a_refused_click_toasts_the_servers_reason_and_gives_the_button_back(self):
        self.assertEqual(self.obs['toast_on_refusal'], ['"Provider Two" is syncing right now.'])
        self.assertTrue(self.obs['enabled_after_refusal'])

    def test_nothing_threw(self):
        self.assertEqual(self.obs['errors'], [])


class DeclinedNumbersTests(_PageJs, unittest.TestCase):
    """When the server declines the numbers, the page says so IN THE SERVER'S WORDS.

    dev/changelog/681. Two different conditions make the totals and the facet rail too
    expensive to compute - the index is temporarily unusable, or the index cannot answer this
    search at all (an airing search with "Show airings that have ended" ticked, which puts
    1.35M ended showings back in scope with nothing able to narrow them). They read
    differently because the remedies differ: wait, versus untick a checkbox.

    Both surfaces used to hardcode the first, so the second one's copy told the reader to wait
    out something that was never going to clear. The server sends one sentence and the page
    renders it - the same one-speller rule the readiness notice above already follows.
    """

    SCENARIO = 'declined_numbers'

    def test_the_rows_are_still_there(self):
        """The whole point: completeness of the answer is what is traded, never its
        existence."""
        self.assertTrue(self.obs['row_count'])

    def test_the_count_line_says_the_total_was_not_counted(self):
        self.assertIn('total not counted', self.obs['count_line_html'])
        self.assertNotIn('counting the total', self.obs['count_line_html'],
                         'a declined total is not coming - saying "counting" promises work '
                         'nobody is doing')

    def test_the_rail_says_its_counts_are_missing_and_the_filters_still_work(self):
        note = self.obs['rail_note_text']
        self.assertIn('Counts not available', note)
        self.assertIn('filters still work', note)

    def test_neither_surface_claims_the_index_is_being_rebuilt(self):
        """The regression this class exists for. Both strings were hardcoded to the degraded
        case, so a healthy search the index simply could not answer was labeled as an
        unindexed one - naming the wrong cause and pointing at the wrong fix."""
        for where, text in (('rail note', self.obs['rail_note_text']),
                            ('rail tooltip', self.obs['rail_note_tip']),
                            ('count tooltip', self.obs['count_tip'])):
            with self.subTest(where=where):
                self.assertNotIn('unindexed', text)
                self.assertNotIn('without its index', text)

    def test_both_tooltips_carry_the_servers_own_reason(self):
        why = _observations()['decline_why']
        self.assertIn(why, self.obs['rail_note_tip'])
        self.assertIn(why, self.obs['count_tip'])

    def test_nothing_was_toasted(self):
        """An incomplete answer over correct rows is not a failure, and an error toast over a
        working page is what a 503 used to produce here."""
        self.assertEqual(self.obs['toasts'], [])


class UncountedPagerTests(_PageJs, unittest.TestCase):
    """The pager of a search whose total was declined or failed (dev/docs/BUGS.md 2026-12-22): the
    server pages without a total, so the rows past page 1 stay reachable by Prev and Next that name
    no count. Nothing is drawn while the total is merely still coming."""

    SCENARIO = 'uncounted_pager'

    def test_a_full_page_offers_next_and_a_plain_page_number(self):
        p = self.obs['first']
        self.assertEqual(p['label'].strip(), 'Page 1')
        self.assertTrue(p['hasPrev'] and p['prevOff'], 'Prev is there and off on page 1')
        self.assertFalse(p['nextOff'])
        self.assertNotIn(' of ', p['label'])

    def test_next_asks_for_the_next_page_and_prev_comes_back(self):
        self.assertEqual(self.obs['page_sent'], '2')
        self.assertFalse(self.obs['second']['prevOff'])
        self.assertEqual(self.obs['back_sent'], '1')

    def test_the_size_menu_is_there_when_a_smaller_size_would_page(self):
        first = self.obs['first']
        self.assertTrue(first['menu'])
        # The size in the address (1) joins the menu's own sizes, so a way back to a larger one stays.
        self.assertTrue({'1', '100', '250', '500'} <= set(first['menuSizes']), first['menuSizes'])

    def test_a_page_that_is_not_full_has_no_next(self):
        self.assertEqual(self.obs['fits']['html'], '')

    def test_an_empty_page_past_the_end_says_so_and_keeps_prev(self):
        self.assertIn('Nothing on page 2', self.obs['past_end_text'])
        self.assertNotIn('No channels match', self.obs['past_end_text'])
        p = self.obs['past_end']
        self.assertTrue(p['hasPrev'] and not p['prevOff'])
        self.assertTrue(p['nextOff'])

    def test_a_counted_total_of_zero_on_a_later_page_is_an_ordinary_no_match(self):
        """The past-the-end text is for a total that is not counted; a real 0 keeps the usual
        words, scope hint and all."""
        text = self.obs['counted_empty_text']
        self.assertIn('No channels match this search', text)
        self.assertNotIn('Nothing on page', text)

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])


class ServedNumbersTests(_PageJs, unittest.TestCase):
    """The control for the class above: neither decline surface may be permanently on."""

    SCENARIO = 'served_numbers'

    def test_no_rail_note_when_the_counts_were_served(self):
        self.assertFalse(self.obs['rail_note_present'])

    def test_no_uncounted_marker_when_the_total_was_served(self):
        self.assertFalse(self.obs['count_uncounted_present'])


class EndedHintTests(_PageJs, unittest.TestCase):
    """BUGS.md 2026-11-04: a search whose every match had ended said only that nothing matched.
    Ended airings carry no count, so an empty result says they were left out."""

    SCENARIO = 'ended_hint'

    def test_an_empty_result_says_ended_airings_are_left_out(self):
        self.assertIn("Ended airings aren't included.", self.obs['empty_text'])
        self.assertIn('Show airings that have ended', self.obs['empty_text'])

    def test_clicking_it_turns_the_option_on(self):
        self.assertNotIn('showpast', self.obs['standing_before'])
        self.assertIn('showpast', self.obs['standing_after'])

    def test_the_hint_goes_once_ended_airings_are_included(self):
        self.assertNotIn('Ended airings', self.obs['empty_text_after'])

    def test_the_channel_grain_never_carries_it(self):
        self.assertNotIn('Ended airings', self.obs['channels_empty_text'])

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])


class FiltersEntryTests(_PageJs, unittest.TestCase):
    """One way into the filters (dev/changelog/2196, 2197): + Filter and Filters open the
    same thing, and the search box menu's Start with a filter choices, which did nothing but
    close the menu (dev/docs/BUGS.md 2026-12-22), are one Add a filter that opens it."""

    SCENARIO = 'filters_entry'

    def test_the_empty_box_offers_one_way_into_the_filters(self):
        self.assertEqual([i.lstrip('+ ') for i in self.obs['empty_box_items']], ['Add a filter'])
        self.assertNotIn('Start with a filter', self.obs['empty_box_groups'])

    def test_add_a_filter_still_shows_filters_after_the_click_that_follows_it(self):
        self.assertTrue(self.obs['menu_item_opens_panel'])
        self.assertTrue(self.obs['menu_closed'])
        self.assertFalse(self.obs['popover_open'])

    def test_plus_filter_and_filters_open_the_same_panel_on_a_desktop(self):
        self.assertTrue(self.obs['filters_btn_toggles_closed'])
        self.assertTrue(self.obs['pill_opens_panel'])
        self.assertFalse(self.obs['pill_opens_popover'])
        self.assertTrue(self.obs['pill_toggles_closed'])
        self.assertTrue(self.obs['filters_btn_opens_panel'])

    def test_both_open_the_filters_sheet_on_a_phone(self):
        self.assertTrue(self.obs['phone_filters_btn_sheet'])
        self.assertEqual(self.obs['phone_filters_btn_sheet'], self.obs['phone_pill_sheet'])

    def test_no_script_errors(self):
        self.assertEqual(self.obs['errors'], [])


class StandingHelpTests(unittest.TestCase):
    """Outside your lineups, and not on your accounts, say what they are about where they are
    shown: the option's tip and its count's (dev/changelog/2196)."""

    def test_the_lineup_options_carry_their_explanation_to_the_page(self):
        from app.channel_search import STANDING_OPTIONS
        helps = {s.key: s.help for s in STANDING_OPTIONS}
        self.assertIn('none of those lists names', helps['showoutside'])
        self.assertIn('none of your accounts carries', helps['showuncarried'])
        with open(os.path.join(REPO, 'app', 'routes', 'channel_search.py'), encoding='utf-8') as fh:
            self.assertIn("'help': s.help", fh.read())
        with open(os.path.join(REPO, 'static', 'js', 'channel-search.js'), encoding='utf-8') as fh:
            js = fh.read()
        self.assertEqual(js.count('${s.help ? `\\n\\n${s.help}` : \'\'}'), 2)


class StandingInversionTests(_PageJs, unittest.TestCase):
    """The standing options after the inversion (dev/changelog/778).

    Every assertion here is about a DIRECTION, because getting one backwards is invisible:
    the page still renders, the request still succeeds, and the list is simply the
    complement of what the reader asked for. Six of the eight options are keyed `show*` and
    remove rows while their key is ABSENT, which pulls three statements apart that used to
    be one - which toggle is lit, which option is hiding, and what the count line says.
    """

    SCENARIO = 'standing_inversion'

    def test_the_disclosure_line_names_each_options_own_noun(self):
        """The reported defect, and the reason the `noun` field exists: at four options on,
        the line read `849 hidden - 752 hidden - 101,916 hidden - 33,401 hidden`. Every
        entry has to be distinguishable without hovering it."""
        entries = self.obs['disclosure_entries']
        self.assertTrue(entries, 'the corpus should have something hidden to disclose')
        nouns = [e.split(' ', 1)[1] for e in entries]
        self.assertEqual(len(set(nouns)), len(nouns), entries)
        self.assertNotIn('hidden', nouns[:len(nouns)] if len(nouns) > 1 else [])

    def test_clicking_a_disclosure_entry_opens_filters_at_its_option(self):
        """It opens the side panel with the option picked out and changes nothing; flipped
        from the count line, the option was gone with no sign of where to turn it back
        (dev/changelog/2196). The option's toggle there ADDS the `show*` key: deleting it
        would be a no-op on exactly the state this entry renders in."""
        key = self.obs['clicked_disclosure_key']
        self.assertNotIn(key, self.obs['standing_before_disclosure_click'])
        self.assertEqual(self.obs['standing_after_disclosure_click'],
                         self.obs['standing_before_disclosure_click'])
        self.assertTrue(self.obs['disclosure_opened_panel'])
        self.assertEqual(self.obs['disclosure_picked_out'], [key])
        self.assertIn('see it in Filters', self.obs['disclosure_tip'])
        self.assertIn(key, self.obs['standing_after_toggle'])

    def test_on_a_phone_the_entry_opens_the_filters_sheet_at_its_option(self):
        self.assertTrue(self.obs['phone_has_disclosure'])
        self.assertTrue(self.obs['phone_disclosure_sheet'])
        self.assertEqual(len(self.obs['phone_disclosure_picked_out']), 1)

    def test_the_count_badge_sits_on_the_option_that_is_hiding_not_the_lit_one(self):
        """`state.standing.has(key)` is what lights a toggle; `standingApplied()` is what
        decides it has anything to report. For a `show*` option those are opposites, so
        using one for the other puts every count on the wrong control."""
        lit = set(self.obs['lit_toggles'])
        counted = set(self.obs['toggles_with_a_count'])
        self.assertTrue(counted, 'the corpus should have an option hiding something')
        self.assertFalse(lit & counted, f'lit={sorted(lit)} counted={sorted(counted)}')

    def test_the_card_is_no_longer_titled_for_exclusions(self):
        """A card called Fixed Exclusions full of "Show ..." toggles contradicts itself."""
        self.assertEqual(self.obs['card_title'], 'Standing options')

    def test_the_card_badge_counts_what_is_being_removed_not_what_is_ticked(self):
        """Those were the same number while every label said "Hide ..."; they are now
        opposites. Every option this grain offers is a `show*` one, so "hiding" is exactly
        "not lit" here - and a badge counting ticks would report how much is getting
        through, beside a list of what is being kept out."""
        hiding = len(self.obs['all_toggles']) - len(self.obs['lit_toggles'])
        self.assertEqual(self.obs['card_badge'], str(hiding))
        self.assertNotEqual(hiding, len(self.obs['lit_toggles']),
                            'the fixture must not have the two halves equal, or this '
                            'assertion cannot tell them apart')


class TuckedColumnsTests(_PageJs, unittest.TestCase):
    """Columns tucked away for room (dev/changelog/1346).

    A desktop window narrower than the visible columns' floors - the facet rail open at
    1440px, the sidebar back at 961 - used to push the row past its box and the Record
    button off the right edge into a sideways scroll. The rightmost columns are now set
    aside, last one first, until the floors fit the room the list has; the Columns button
    and the picker both say which, and nothing is saved.
    """

    SCENARIO = 'tucked'

    def test_with_room_nothing_is_tucked(self):
        self.assertEqual(self.obs['wide_btn']['text'], 'Columns')
        self.assertEqual(self.obs['wide_btn']['tip'], '')
        self.assertIn('Health', self.obs['wide_head'])

    def test_the_rightmost_columns_go_until_the_row_fits(self):
        """870px of room against the airing grain's five default columns: Groups and
        Description go, When, Health and Channel stay, and the Record button is still on
        every row."""
        head = self.obs['narrow_head']
        self.assertNotIn('Merged channels', head)
        self.assertNotIn('Description', head)
        for kept in ('Program', 'When', 'Health', 'Channel'):
            self.assertIn(kept, head, head)
        self.assertEqual(self.obs['narrow_record_buttons'], self.obs['narrow_rows'])
        self.assertGreater(self.obs['narrow_rows'], 0)
        # Every row draws exactly the header's cells: tick, logo, Program, three columns,
        # the Record track.
        self.assertEqual(set(self.obs['narrow_cells']), {7}, self.obs['narrow_cells'])
        self.assertNotIn('84px', self.obs['narrow_track'])

    def test_the_button_and_the_picker_say_which_are_tucked(self):
        self.assertEqual(self.obs['narrow_btn']['text'], 'Columns 2 tucked')
        self.assertIn('Merged channels, Description', self.obs['narrow_btn']['tip'])
        picker = {p['col']: p for p in self.obs['narrow_picker']}
        for key in ('desc', 'groups'):
            self.assertTrue(picker[key]['checked'], 'a tucked column is still on')
            self.assertTrue(picker[key]['tucked'], key)
        for key in ('when', 'health', 'channel'):
            self.assertFalse(picker[key]['tucked'], key)

    def test_the_sort_column_goes_last(self):
        """700px sorted by Channel: Health goes instead of the Channel column the list is
        ordered by, so the sort runs on a column that is on screen as long as any other
        column can give."""
        head = self.obs['sorted_head']
        self.assertIn('Channel', head)
        self.assertNotIn('Health', head)
        self.assertEqual(self.obs['sorted_btn']['text'], 'Columns 3 tucked')

    def test_at_the_floor_only_the_program_and_record_remain_and_the_sort_is_named(self):
        """400px of room, the airing grain's default sort (When): every column is tucked, When
        last, the Record button is still on every row, and the button's tip says the list is
        still sorted by When."""
        head = self.obs['floor_head']
        for gone in ('When', 'Health', 'Channel', 'Description', 'Groups'):
            self.assertNotIn(gone, head, head)
        self.assertIn('Program', head)
        self.assertEqual(self.obs['floor_btn']['text'], 'Columns 5 tucked')
        self.assertIn('still sorted by When', self.obs['floor_btn']['tip'])
        self.assertEqual(self.obs['floor_record_buttons'], self.obs['narrow_rows'])

    def test_a_phone_tucks_nothing(self):
        self.assertEqual(self.obs['phone_btn']['text'], 'Fields')
        self.assertGreater(self.obs['phone_cards'], 0)

class UncarriedRowTests(_PageJs, unittest.TestCase):
    """A channel a lineup names that no account has a row for (dev/changelog/2048)."""
    SCENARIO = 'uncarried'

    def test_it_is_drawn_as_a_row_and_as_a_card(self):
        for form in ('desktop', 'phone'):
            self.assertTrue(self.obs[form]['found'], form)
            self.assertEqual(self.obs[form]['name'].strip(), 'Movie Vault', form)
        self.assertIn('arow', self.obs['desktop']['classes'].split())
        self.assertIn('ccard', self.obs['phone']['classes'].split())

    def test_its_name_and_logo_open_its_own_page(self):
        want = f'/channels/provider/{self.obs["id"]}'
        for form in ('desktop', 'phone'):
            self.assertIn(want, self.obs[form]['links'], form)
            self.assertNotIn(f'/channels/{self.obs["id"]}', self.obs[form]['links'], form)

    def test_it_cannot_be_selected_and_select_all_leaves_it_out(self):
        for form in ('desktop', 'phone'):
            self.assertFalse(self.obs[form]['has_checkbox'], form)
            self.assertTrue(self.obs[form]['select_all_found'], form)
            self.assertEqual(self.obs[form]['ordinary_rows'], 1, form)
            # Select all ticked the one ordinary row and nothing else.
            self.assertEqual(len(self.obs[form]['checked_ids']), 1, form)
            self.assertNotIn(str(self.obs['id']), self.obs[form]['checked_ids'], form)

    def test_it_says_it_is_on_no_subscription_and_what_else_it_is_called(self):
        for form in ('desktop', 'phone'):
            marks = self.obs[form]['marks']
            self.assertIn('Not on your accounts', marks, form)
            self.assertTrue(any('Also listed' in (m or '') for m in marks), form)

    def test_a_cell_it_cannot_fill_gives_the_reason(self):
        reasons = ' '.join(self.obs['desktop']['reasons'])
        self.assertIn('None of your accounts lists this channel', reasons)
        # A phone has no hover: the reason rides on the card's own value.
        self.assertIn('None of your accounts lists this channel',
                      ' '.join(self.obs['phone']['card_reasons']))

    def test_it_is_not_drawn_as_a_channel_that_was_removed(self):
        for form in ('desktop', 'phone'):
            self.assertNotIn('is-removed', self.obs[form]['classes'].split(), form)


class CollectionDialogsTests(_PageJs, unittest.TestCase):
    """Search's Make a channel collection and Add to a channel collection dialogs, and their
    "Also put it on the IPTV output" box (dev/changelog/2262): what each posts and says. The
    routes behind them are tests/test_channel_collections.py::OnTheOutputTests."""

    SCENARIO = 'collection_dialogs'
    ALSO = 'Also put it on the IPTV output, as a category that takes its name'

    def test_make_with_no_name_posts_nothing_and_asks_for_one(self):
        self.assertEqual(self.obs['make_empty_name'], {'posts': 0, 'toasts': ['Type a name.']})

    def test_make_posts_the_search_and_leaves_the_output_alone_unless_ticked(self):
        plain = self.obs['make_plain']
        self.assertTrue(plain['shown'])
        self.assertEqual(plain['label'], self.ALSO)
        self.assertEqual(plain['posts'], 1)
        self.assertEqual((plain['body']['name'], plain['body']['on_output']), ('Racing', False))
        self.assertIsInstance(plain['body']['search'], str)
        self.assertEqual(plain['said']['message'], 'Racing was made with 3 channels.')

    def test_make_with_the_box_ticked_asks_for_the_output_and_says_the_category(self):
        on = self.obs['make_on_output']
        self.assertEqual(on['posts'], 1)
        self.assertIs(on['body']['on_output'], True)
        self.assertEqual(on['said']['message'],
                         'Racing was made with 3 channels. It is on the IPTV output as the category Racing.')

    def test_add_offers_the_collections_there_are_and_posts_the_ticked_channel(self):
        add = self.obs['add']
        self.assertTrue(add['shown'])
        self.assertEqual(add['title'], 'Add 1 channel to a channel collection')
        self.assertEqual(add['offers'], ['Films (2 channels)'])
        self.assertEqual(add['label'], self.ALSO)
        self.assertEqual(add['posts'], 1)
        self.assertEqual(add['body'], {'name': 'Picked', 'channel_ids': [add['ticked_id']], 'on_output': True})
        self.assertEqual(len(add['toasts']), 1)
        self.assertIn('1 channel was added to Picked, a new channel collection with a health check of its own.',
                      add['toasts'][0])
        self.assertIn('It is on the IPTV output as the category Picked.', add['toasts'][0])


class CategoryDialogTests(_PageJs, unittest.TestCase):
    """Search's + Category (dev/changelog/2467): what it offers, posts and says. The routes behind it
    are tests/test_own_category_pages.py::FromSearchTests."""

    SCENARIO = 'category_dialog'
    API = '/api/iptv-output/arrange/categories'

    def test_the_button_counts_what_is_ticked_and_leaves_it_ticked(self):
        self.assertEqual((self.obs['zero'], self.obs['label'], self.obs['still_ticked']),
                         ('+ Category (0)', '+ Category (1)', '+ Category (1)'))

    def test_it_offers_the_categories_there_are_and_wants_a_name_for_a_new_one(self):
        seen = self.obs['no_name']
        self.assertEqual(seen['title'], 'Add 1 channel to a category')
        self.assertIn('stays in any category it is in already', seen['text'])
        self.assertEqual(seen['offers'], ['Late (hidden from players)', 'Sports'])
        self.assertEqual((seen['posts'], seen['toasts']), ([], ['Type a name.']))

    def test_a_new_one_is_made_with_them_in_one_request(self):
        seen = self.obs['made']
        self.assertEqual(seen['posts'], [{'url': self.API, 'body': {
            'name': 'Picks', 'place': 'bottom', 'channels': [self.obs['ticked_id']]}}])
        self.assertIn('1 channel was added to Picks, a new category at the end of the list.', seen['toasts'][0])
        self.assertIn('href="/iptv-output/arrange/12"', seen['toasts'][0])

    def test_one_there_already_is_added_to(self):
        seen = self.obs['added']
        self.assertEqual(seen['posts'], [{'url': f'{self.API}/7/add', 'body': {'channels': [self.obs['ticked_id']]}}])
        self.assertIn('IPTV players get it the next time', seen['toasts'][0])
        self.assertIn('href="/iptv-output/arrange/7"', seen['toasts'][0])

    def test_picking_the_one_already_showing_chooses_it(self):
        self.assertEqual([p['url'] for p in self.obs['showing']['posts']], [f'{self.API}/3/add'])

    def test_one_turned_off_there_before_is_said_and_not_promised(self):
        toast = self.obs['was_off']['toasts'][0]
        self.assertIn('It was turned off there before, and still is.', toast)
        self.assertNotIn('the next time', toast)

    def test_a_hidden_one_does_not_promise_players_anything(self):
        toast = self.obs['hidden']['toasts'][0]
        self.assertIn('The category is hidden from players.', toast)
        self.assertNotIn('the next time', toast)


if __name__ == '__main__':
    unittest.main()
