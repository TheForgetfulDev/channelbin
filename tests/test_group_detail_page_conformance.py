"""The channel-group detail page's member list against the design that produced it.

`dev/changelog/755` ported the member list out of `dev/mockups/33-group-detail-desktop.html`
under the porting contract in `dev/docs/DESIGN-channel-groups-model.md` §17. Before it, no UI
anywhere wrote `ChannelGroupMember.recording_enabled`, so no group created since
`dev/changelog/741` could ever be promoted out of health-check-only.

Each case here is a decision a careless edit would quietly undo:

  * **The two participation columns exist and are sortable** (§4.2, DECIDED 6). Two
    checkboxes were chosen over a multiselect *precisely* so each can be sorted and
    filtered on its own; a list that cannot do both has missed the point of the columns.
  * **A stored group's rows carry the two switches, and nothing is "disabled"** (DECIDED 3:
    membership is indicators, not a status). The derived flag is gone rather than renamed -
    keeping it would also have left every member unselectable for the bulk switches, since
    a disabled row carries no checkbox.
  * **The system group is the opposite case** and keeps `disabled`: its membership is
    computed, so it has no participation columns to show and its rows carry
    `Channel.test_enabled` instead.
  * **`format_blocked` comes from `format_eligible_members()`**, the one helper every
    selection site asks - never re-derived here. Two answers to "which members may serve"
    is a disagreement the user sees as a row claiming a member is skipped while the
    recorder picks it (`CLAUDE.md` "Format lock filters, health score ranks").
  * **No participation control is ever disabled** (§4.1). The lock filters where members
    are chosen and writes nothing, so a member the lock currently skips keeps a live
    control and the pill beside its name explains it.
  * **Both write paths go through the one route, and therefore the one writer.** The bulk
    endpoint validates its field server-side and reports what actually moved - enforcement
    never lives in whichever control happened to post it.

The pills and the dim are rendered by `static/js/group-detail.js` from these payload
fields, so what is asserted here is the payload and the markup that carries it; the browser
half (the fixed-width grid tracks) is what the Playwright pass covers, because jsdom
computes no layout.

Runs against a throwaway temp SQLite DB - never the live dvr.db.
  python3 -m unittest tests.test_group_detail_page_conformance
"""
import json
import os
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.support.app import make_test_app  # noqa: E402
from tests.support.seed import (make_account, make_channel, make_group,  # noqa: E402
                                make_channel_test, make_test_job)
from app import db  # noqa: E402
from app.database import ChannelGroupMember, ChannelGroupEvent  # noqa: E402

from tests.support.page_source import read_source  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_read = read_source


class GroupDetailPayloadTests(unittest.TestCase):
    """What the row payload must carry for the member list to render at all."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            self.a = make_channel(acct, name='FS1 A')
            self.b = make_channel(acct, name='FS1 B')
            grp = make_group('FS1', members=[self.a, self.b], recording=False)
            self.gid = grp.id
            self.aid, self.bid = self.a.id, self.b.id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _rows(self):
        r = self.client.get(f'/api/channel-groups/{self.gid}/detail-rows')
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        return {row['channel_name']: row for row in data['rows']}, data

    def _lock_to(self, resolution, fps):
        """Set the strategy and the lock through the app's own endpoints.

        Deliberately not a direct model write: the test client reuses one scoped session
        across requests, so a group mutated in a test app_context is still served from the
        request session's identity map and the next request reads the pre-lock values.
        Going through the routes is both the honest write path and the one that cannot go
        stale."""
        r = self.client.post(f'/api/channel-groups/{self.gid}/format-strategy',
                             json={'strategy': 'manual'})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        r = self.client.post(f'/api/channel-groups/{self.gid}/format',
                             json={'resolution': resolution, 'fps': fps})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    def test_rows_carry_both_participation_switches(self):
        """Without these two fields the switch columns have nothing to render."""
        rows, _ = self._rows()
        for row in rows.values():
            self.assertIn('recording_enabled', row)
            self.assertIn('test_enabled', row)
        # make_group(recording=False) is the production default: created as a health check.
        self.assertFalse(rows['FS1 A']['recording_enabled'])
        self.assertTrue(rows['FS1 A']['test_enabled'])

    def test_stored_group_marks_nothing_disabled(self):
        """DECIDED 3. A recording-off member is a choice, not a status - and a disabled row
        carries no select checkbox, which would make it unreachable by the bulk switches."""
        with self.app.app_context():
            m = ChannelGroupMember.query.filter_by(group_id=self.gid, channel_id=self.aid).first()
            m.recording_enabled = False  # participation-write-ok: fixture setup
            db.session.commit()
        rows, _ = self._rows()
        self.assertFalse(any(row['disabled'] for row in rows.values()))
        self.assertIsNone(rows['FS1 A']['disabled_tip'])

    def test_format_blocked_follows_the_lock_and_only_the_lock(self):
        """§16.1's pill names the LOCK, not the derived reference: an unlocked group still
        auto-derives one from its best member, and nothing enforces that."""
        with self.app.app_context():
            from app.database import Channel
            make_channel_test(db.session.get(Channel, self.aid), all_null=False,
                              status='COMPLETED', resolution='1280x720', fps=60.0)
            make_channel_test(db.session.get(Channel, self.bid), all_null=False,
                              status='COMPLETED', resolution='1920x1080', fps=60.0)
            for m in ChannelGroupMember.query.filter_by(group_id=self.gid).all():
                m.recording_enabled = True  # participation-write-ok: fixture setup
            db.session.commit()

        # Nobody records from it yet, so no lock is in force and nothing is blocked
        # even though the two members genuinely differ.
        rows, data = self._rows()
        self.assertIsNone(data['lock_label'])
        self.assertFalse(any(row['format_blocked'] for row in rows.values()))

        self._lock_to('1920x1080', 60)

        rows, data = self._rows()
        self.assertEqual(data['lock_label'], '1920x1080 @ 60')
        self.assertTrue(rows['FS1 A']['format_blocked'])
        self.assertFalse(rows['FS1 B']['format_blocked'])

    def test_the_duplicates_modal_keeps_the_sitting_out_flag(self):
        """DECIDED 3 reaches the ROW, not every consumer. The duplicates modal is picking
        which of several identical feeds to keep, renders no status pill and no select
        checkbox, and "this one is sitting out" is a fact worth having in that decision."""
        with self.app.app_context():
            from app.database import Channel
            shared = 'http://example.test/live/dup'
            for cid in (self.aid, self.bid):
                db.session.get(Channel, cid).stream_url = shared
            m = ChannelGroupMember.query.filter_by(group_id=self.gid, channel_id=self.bid).first()
            m.test_enabled = False  # participation-write-ok: fixture setup
            db.session.commit()
        _, data = self._rows()
        by_id = {c['channel_id']: c for c in data['dup_groups'][0]['channels']}
        self.assertFalse(by_id[self.aid]['disabled'])
        self.assertTrue(by_id[self.bid]['disabled'])

    def test_zero_survivors_blocks_nobody(self):
        """A lock that would leave nothing is bypassed (§15.2), so no row may claim it was
        skipped - the recording is about to run from one of them."""
        with self.app.app_context():
            from app.database import Channel
            for cid in (self.aid, self.bid):
                make_channel_test(db.session.get(Channel, cid), all_null=False,
                                  status='COMPLETED', resolution='1280x720', fps=60.0)
            for m in ChannelGroupMember.query.filter_by(group_id=self.gid).all():
                m.recording_enabled = True  # participation-write-ok: fixture setup
            db.session.commit()
        self._lock_to('1920x1080', 60)
        rows, _ = self._rows()
        self.assertFalse(any(row['format_blocked'] for row in rows.values()))


class BulkParticipationRouteTests(unittest.TestCase):
    """The bulk half of the switch. Enforcement lives server-side."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            self.chans = [make_channel(acct, name=f'FS1 {i}') for i in range(3)]
            grp = make_group('FS1', members=self.chans, recording=False)
            self.gid = grp.id
            self.ids = [c.id for c in self.chans]
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _post(self, **body):
        return self.client.post(f'/api/channel-groups/{self.gid}/members/participation/bulk',
                                json=body)

    def test_turns_the_switch_on_for_every_named_member(self):
        r = self._post(field='recording_enabled', channel_ids=self.ids, enabled=True)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['moved'], 3)
        with self.app.app_context():
            self.assertTrue(all(m.recording_enabled for m in
                                ChannelGroupMember.query.filter_by(group_id=self.gid).all()))

    def test_moved_counts_what_changed_not_what_was_submitted(self):
        """A switch already where it was asked to go is not something that happened, and
        the toast reads off this number."""
        self._post(field='recording_enabled', channel_ids=self.ids[:2], enabled=True)
        r = self._post(field='recording_enabled', channel_ids=self.ids, enabled=True)
        self.assertEqual(r.get_json()['moved'], 1)

    def test_every_move_lands_in_the_group_event_log(self):
        """§4.5. A bulk path that wrote the columns itself would move three switches with
        no trace on any surface - which is the defect dev/changelog/748 fixed for the
        single-member path."""
        self._post(field='test_enabled', channel_ids=self.ids, enabled=False)
        with self.app.app_context():
            evs = ChannelGroupEvent.query.filter_by(
                group_id=self.gid, event_type='GROUP_MEMBER_PARTICIPATION').all()
            self.assertEqual(len(evs), 3)
            self.assertTrue(all('Health check turned off' in e.detail for e in evs))

    def test_unknown_field_is_refused(self):
        r = self._post(field='in_guide', channel_ids=self.ids, enabled=True)
        self.assertEqual(r.status_code, 400)
        self.assertIn('in_guide', r.get_json()['error'])

    def test_empty_or_missing_channel_ids_is_refused(self):
        for body in ({'field': 'recording_enabled', 'enabled': True},
                     {'field': 'recording_enabled', 'channel_ids': [], 'enabled': True},
                     {'field': 'recording_enabled', 'channel_ids': 'all', 'enabled': True}):
            with self.subTest(body=body):
                r = self.client.post(
                    f'/api/channel-groups/{self.gid}/members/participation/bulk', json=body)
                self.assertEqual(r.status_code, 400)

    def test_channels_outside_the_group_are_a_404(self):
        r = self._post(field='recording_enabled', channel_ids=[999999], enabled=True)
        self.assertEqual(r.status_code, 404)

    def test_missing_group_is_a_404(self):
        r = self.client.post('/api/channel-groups/999999/members/participation/bulk',
                             json={'field': 'recording_enabled', 'channel_ids': [1],
                                   'enabled': True})
        self.assertEqual(r.status_code, 404)


class MemberListMarkupTests(unittest.TestCase):
    """The controls DECIDED 6 exists for, in the page and in its renderer."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            ch = make_channel(acct, name='FS1 A')
            self.gid = make_group('FS1', members=[ch], recording=False).id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def test_page_carries_the_filter_bar_and_both_bulk_menus(self):
        """One "+ Filter" chip, not a control per dimension (DESIGN.md 3.11,
        dev/changelog/767) - and it ships unconditionally, because which dimensions are
        offered is the registry's `available()` rather than a Jinja conditional."""
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        self.assertIn('id="gd-filter-chips"', html)
        self.assertIn('id="gd-filter-menu"', html)
        self.assertIn('js/filter-bar.js', html)
        for gone in ('id="gd-filter-part"', 'id="gd-filter-status"',
                     'id="gd-filter-account"', 'id="gd-filter-tested"'):
            self.assertNotIn(gone, html, 'a standing filter control is back on the bar')
        self.assertIn('id="gd-bulk-rec"', html)
        self.assertIn('id="gd-bulk-test"', html)
        for verb in ('data-bulk="rec:on"', 'data-bulk="rec:off"',
                     'data-bulk="test:on"', 'data-bulk="test:off"'):
            self.assertIn(verb, html)

    def test_a_group_without_a_check_still_gets_the_selection_bar(self):
        """The bulk switches are a stored group's verbs whether or not it can test."""
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        self.assertIn('id="gd-select-all"', html)

    def test_both_columns_are_offered_and_sortable(self):
        from app.routes.channel_groups import GROUP_DETAIL_COLUMNS
        for key in ('check', 'channel'):
            self.assertIn('rec', GROUP_DETAIL_COLUMNS[key])
            self.assertIn('test', GROUP_DETAIL_COLUMNS[key])
        # The system group has no memberships, so it must not advertise either column.
        self.assertNotIn('rec', GROUP_DETAIL_COLUMNS['system'])
        self.assertNotIn('test', GROUP_DETAIL_COLUMNS['system'])

        js = _read('static/js/group-detail.js')
        self.assertIn("rec: true, test: true", js)          # COL_SORTABLE
        self.assertIn("case 'rec': return r.recording_enabled", js)
        self.assertIn("case 'test': return r.test_enabled", js)

    def test_no_participation_control_is_ever_disabled(self):
        """§4.1. Round 2's disabled control is the shape the sixth pass deleted: the lock
        filters at selection time, so the switch stays the user's and the pill explains."""
        js = _read('static/js/group-detail.js')
        cell = js[js.index('function partCell('):js.index('function cell(')]
        self.assertNotIn('disabled', cell)
        css = _read('static/css/style.css')
        self.assertNotIn('.gd-part .switch input[disabled]', css)

    def test_the_row_expand_fallback_does_not_swallow_a_switch_click(self):
        """A .switch paints its .knob over its own input, so a real click lands on the
        knob - a SIBLING of the input, which `closest('input')` misses. The fallback then
        called renderTable() and replaced the tbody before the label's forwarded activation
        reached the live input, so the row expanded and nothing was ever posted
        (dev/docs/BUGS.md 2026-08-19 @ 06:41:09 PM ET).

        This is a SOURCE assertion, not a behavioral one: the defect is a hit-testing and
        event-ordering interaction that jsdom cannot reproduce, and it was found in a real
        browser. It guards the selector against being trimmed back, and nothing more."""
        js = _read('static/js/group-detail.js')
        self.assertIn("closest('a, button, input, label.switch, .pick-cell')", js)

    def test_a_full_width_phone_search_needs_its_parent_to_stretch(self):
        """`.card-head-actions .search-wrap { width: 100% }` resolved against a
        shrink-to-fit parent, so the phone search box stayed a ~190px stub floating in a
        full-width card head. Measured at 375px in a browser; jsdom computes no layout, so
        this asserts the rule exists rather than the width it produces."""
        css = _read('static/css/style.css')
        phone = css[css.index('@media (max-width: 960px)'):]
        idx = phone.index('.card-head-actions .search-wrap')
        before = phone[max(0, idx - 700):idx]
        # BOTH are needed: the head must wrap so the actions get their own line, and the
        # actions box must then stretch across it. Either alone leaves the ~191px stub.
        self.assertIn('.card-head { flex-wrap: wrap; }', before)
        self.assertIn('.card-head-actions { width: 100%; margin-left: 0; }', before)

    def test_the_dead_member_toggle_endpoints_are_gone_from_the_client(self):
        """dev/changelog/741 replaced members/enable + members/disable with one
        participation route, and the row kebab kept calling the deleted pair."""
        js = _read('static/js/group-detail.js')
        self.assertNotIn("members/enable", js)
        self.assertNotIn("members/disable", js)


class ParticipationFilterTests(unittest.TestCase):
    """DECIDED 6's deciding factor: filterable by each switch, independently. Since
    dev/changelog/767 the four standing controls are one "+ Filter" chip over the shared
    static/js/filter-bar.js, so each of these is a FILTER_DIMS entry."""

    def test_every_dimension_reaches_the_one_predicate(self):
        """Adding a filter dimension means an entry in the ONE registry - a second
        consumer can shadow rows the first one showed (the guide's health and tag filters
        were each missed by computeVisibleSegments in turn)."""
        js = _read('static/js/group-detail.js')
        matches = js[js.index('function matches(r)'):js.index('function visibleRows(')]
        self.assertIn('filterBar.matches(r)', matches)
        # The search term is the one thing that is NOT a dimension (it is a text box, not
        # a chip), so it stays here - and no row field may be read alongside it.
        for field in ('r.recording_enabled', 'r.test_enabled', 'r.account_id', 'r.last_test'):
            self.assertNotIn(field, matches, f'{field} is filtered outside the registry')

    def test_recording_and_health_check_are_two_dimensions_so_they_keep_anding(self):
        """"Recording on AND not tested" is the setup 16.1 warns about, so it has to be a
        question the list can answer. One "Participation" dimension would OR them."""
        js = _read('static/js/group-detail.js')
        dims = js[js.index('const FILTER_DIMS = ['):js.index('const filterBar = createFilterBar(')]
        self.assertIn("k: 'rec'", dims)
        self.assertIn("k: 'test'", dims)
        self.assertIn('r.recording_enabled', dims)
        self.assertIn('r.test_enabled', dims)

    def test_each_dimension_is_gated_on_the_facet_that_gives_it_meaning(self):
        """The participation switches only exist on a stored group and the status/test-age
        questions only on one with a health check. A dimension offered anyway is a menu row
        that can only ever narrow the list to nothing."""
        js = _read('static/js/group-detail.js')
        dims = js[js.index('const FILTER_DIMS = ['):js.index('const filterBar = createFilterBar(')]
        self.assertEqual(dims.count('available: () => G.hasChannel'), 2)
        # Every group carries a check (dev/changelog/1077), so the status and test-age
        # dimensions are never gated.
        self.assertEqual(dims.count('available: () => true'), 2)
        self.assertNotIn('G.hasCheck', js)

    def test_initial_state_is_nothing_active(self):
        """Server-rendered initial state must equal the "nothing active" state - JS may
        upgrade it, never be required to calm it down. The chip row ships holding only the
        + Filter control, and the popover ships empty."""
        tpl = _read('templates/channels/_check_channels_card.html')
        block = tpl[tpl.index('id="gd-filter-chips"'):tpl.index('class="list-bar-r"')]
        self.assertNotIn('active-filter', block)
        self.assertIn('<div class="menu pop-left" id="gd-filter-menu"></div>', block)

    def test_the_status_filter_ignores_the_transient_testing_overlay(self):
        """A row being re-measured keeps the status it is being re-measured FROM, so a
        filtered list does not blink a row out for the seconds a test sits on it - and so
        the popover's per-value counts stay honest, which they could not be if a row under
        test matched every status at once."""
        js = _read('static/js/group-detail.js')
        fn = js[js.index('function filterStatus(r)'):js.index('function canExpand(')]
        self.assertNotIn('TESTING', fn)
        dims = js[js.index('const FILTER_DIMS = ['):js.index('const filterBar = createFilterBar(')]
        self.assertIn('filterStatus(r) === v', dims)


# ── dev/changelog/756 - the format strategy control and the banner stack ─────
#
# §4.4's eight-value setting had no dropdown, so every group was stuck on the
# default and nothing exercised the engine #7 built. §16's banners are
# the whole of what the app says about a questionable setup, since nothing is
# auto-corrected (§4.1) and almost nothing is refused (§4.3, §15) - which makes their
# gating a behavior, not decoration.


class BannerFactsTests(unittest.TestCase):
    """The payload §16's banners are gated and counted on - decided server-side, because
    two answers to "do these members span more than one format" is a disagreement the user
    reads as the page arguing with itself."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            self.a = make_channel(acct, name='FS1 A')
            self.b = make_channel(acct, name='FS1 B')
            self.a.epg_channel_id, self.b.epg_channel_id = 'fs1.us', 'fox1.us'
            grp = make_group('FS1', members=[self.a, self.b], recording=True, in_guide=False)
            self.gid, self.aid, self.bid = grp.id, self.a.id, self.b.id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _warn(self):
        r = self.client.get(f'/api/channel-groups/{self.gid}/detail-rows')
        self.assertEqual(r.status_code, 200)
        return r.get_json()['warnings']

    def _measure(self, differing=True):
        from app.database import Channel
        with self.app.app_context():
            make_channel_test(db.session.get(Channel, self.aid), all_null=False,
                              status='COMPLETED', resolution='1920x1080', fps=60.0)
            make_channel_test(db.session.get(Channel, self.bid), all_null=False,
                              status='COMPLETED',
                              resolution='1280x720' if differing else '1920x1080', fps=60.0)
            db.session.commit()

    def _strategy(self, value):
        r = self.client.post(f'/api/channel-groups/{self.gid}/format-strategy',
                             json={'strategy': value})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        return r.get_json()

    def test_payload_carries_the_banner_facts(self):
        """Without these the banner region renders nothing at all."""
        w = self._warn()
        for key in ('strategy', 'manages_format', 'is_source', 'muted', 'recording_count',
                    'format_blocked_count', 'format_override', 'format_warns',
                    'no_winner', 'epg_ids', 'epg_missing_count'):
            self.assertIn(key, w)

    def test_a_group_nobody_records_from_is_not_a_recording_source(self):
        """§16 gates every warning on whether a member has Recording on, not on in_guide
        and not on the strategy (dev/changelog/1077): a group made purely for health
        checking should not be warned at all, whatever strategy it carries."""
        for cid in (self.aid, self.bid):
            # `confirm`: the last switch off is 15's gate, and this is that switch.
            r = self.client.post(f'/api/channel-groups/{self.gid}/members/participation',
                                 json={'channel_id': cid, 'field': 'recording_enabled',
                                       'enabled': False, 'confirm': True})
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        w = self._warn()
        self.assertEqual(w['strategy'], 'highest_score')
        self.assertFalse(w['is_source'])
        self.assertEqual(w['recording_count'], 0)

    def test_unmanaged_is_a_source_that_manages_no_format(self):
        """The two flags are not the same question, and `unmanaged` is the value that
        separates them - it records, and it enforces nothing."""
        self._strategy('unmanaged')
        w = self._warn()
        self.assertTrue(w['is_source'])
        self.assertFalse(w['manages_format'])

    def test_format_warns_counts_only_recording_enabled_members(self):
        """§16.1: "If record is disabled then no need to show the same warnings, because it
        isn't set to record anyways" - a member sitting out is not part of what this group
        would record, so it is not part of what the warning describes (dev/changelog/925)."""
        self._measure(differing=True)
        self._strategy('manual')
        r = self.client.post(f'/api/channel-groups/{self.gid}/format',
                             json={'resolution': '1920x1080', 'fps': 60})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(self._warn()['format_warns'])

        r = self.client.post(f'/api/channel-groups/{self.gid}/members/participation',
                             json={'channel_id': self.bid, 'field': 'recording_enabled',
                                   'enabled': False})
        self.assertEqual(r.status_code, 200)
        w = self._warn()
        self.assertFalse(w['format_warns'])
        self.assertEqual(w['recording_count'], 1)

    def test_blocked_count_and_override_are_read_together(self):
        """§15.2. `format_blocked_count` is empty under an override by design - the lock
        that left nothing is bypassed, so it blocks nobody - which is exactly why the
        banner reads the two facts rather than deriving one from the other."""
        self._measure(differing=True)
        self._strategy('manual')
        r = self.client.post(f'/api/channel-groups/{self.gid}/format',
                             json={'resolution': '1920x1080', 'fps': 60})
        self.assertEqual(r.status_code, 200)
        w = self._warn()
        self.assertEqual(w['format_blocked_count'], 1)
        self.assertFalse(w['format_override'])

        # Pin a format NO member reports: every willing member is filtered out, so the
        # lock is bypassed rather than the recording abandoned.
        r = self.client.post(f'/api/channel-groups/{self.gid}/format',
                             json={'resolution': '3840x2160', 'fps': 60})
        self.assertEqual(r.status_code, 200)
        w = self._warn()
        self.assertTrue(w['format_override'])
        self.assertEqual(w['format_blocked_count'], 0)
        self.assertIsNotNone(w['override_member_name'])

    def test_epg_tally_separates_missing_from_mismatched(self):
        """§8. A member with no EPG id is unknown, not mismatched - and the banner says so
        rather than reading as an accusation against a feed that simply has no listings."""
        w = self._warn()
        self.assertEqual(sorted(e['epg_channel_id'] for e in w['epg_ids']),
                         ['fox1.us', 'fs1.us'])
        self.assertEqual(w['epg_missing_count'], 0)

        # A third feed with no listings at all. Added through the route rather than by
        # mutating a row in an app_context: the test client reuses one scoped session, so
        # a model write here is served stale by the next request (see _lock_to above).
        from app.database import Account, Channel
        with self.app.app_context():
            acct = db.session.get(Account, Channel.query.get(self.aid).account_id)
            bare = make_channel(acct, name='FS1 C')
            bare.epg_channel_id = None
            db.session.commit()
            bare_id = bare.id
        # `force`: the group records, so an untested newcomer draws the soft
        # unverified-format warning first (dev/changelog/762); this test is about EPG ids.
        r = self.client.post(f'/api/channel-groups/{self.gid}/members',
                             json={'channel_ids': [bare_id], 'force': True})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        r = self.client.post(f'/api/channel-groups/{self.gid}/members/participation',
                             json={'channel_id': bare_id, 'field': 'recording_enabled',
                                   'enabled': True})
        self.assertEqual(r.status_code, 200)

        w = self._warn()
        self.assertEqual(len(w['epg_ids']), 2, 'the bare member adds no id to the tally')
        self.assertEqual(w['epg_missing_count'], 1)

    def test_no_winner_is_reported_while_it_is_true(self):
        """Right after a database wipe every group is here, so a banner that appeared only
        at the GROUP_FORMAT_STRATEGY_BLOCKED transition would be missing for exactly the
        people who need it."""
        self._strategy('highest_bitrate')
        w = self._warn()
        self.assertTrue(w['no_winner'])
        self.assertTrue(w['no_winner_rationale'])

        self._measure(differing=False)
        self._strategy('highest_bitrate')
        self.assertFalse(self._warn()['no_winner'])

    def test_the_system_group_has_no_banner_facts(self):
        """It has no memberships, so there is nothing about it to warn about."""
        from app.database import ChannelGroup
        with self.app.app_context():
            sid = ChannelGroup.query.filter_by(is_system=True).first().id
        r = self.client.get(f'/api/channel-groups/{sid}/detail-rows')
        self.assertIsNone(r.get_json()['warnings'])


class FloatingFormatDisclosureTests(unittest.TestCase):
    """§16.1's no-lock case (`dev/changelog/765`): a group whose format FLOATS still says
    which members a recording starting right now would leave behind.

    A group under `highest_score` filters nobody, so no row is `format_blocked` and the page
    used to say nothing at all - while §5.1's pin made the divergence real anyway, because a
    run keeps the format of its first segment and cannot fail over to a member reporting
    another one. The server already computed the per-row `mismatch` flag and serialized it;
    nothing rendered it.

    Two facts carry the surface, and both are decided here rather than in the client so the
    dimmed rows and the Group format chip's tally cannot disagree.
    """

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            self.lead = make_channel(acct, name='FS1 lead')
            self.other = make_channel(acct, name='FS1 1080p')
            self.untested = make_channel(acct, name='FS1 unknown')
            grp = make_group('FS1', members=[self.lead, self.other, self.untested],
                             recording=True, in_guide=False)
            self.gid = grp.id
            self.lead_id, self.other_id = self.lead.id, self.other.id
            self.untested_id = self.untested.id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _measure(self, lead_res='1280x720', other_res='1920x1080'):
        """Give the lead the higher bitrate so rank_members puts it on top: the three
        members tie at the unscored neutral, and bitrate is the tie-break before id."""
        from app.database import Channel
        with self.app.app_context():
            make_channel_test(db.session.get(Channel, self.lead_id), all_null=False,
                              status='COMPLETED', resolution=lead_res, fps=59.94,
                              bitrate_kbps=6000.0)
            make_channel_test(db.session.get(Channel, self.other_id), all_null=False,
                              status='COMPLETED', resolution=other_res, fps=59.94,
                              bitrate_kbps=3000.0)
            db.session.commit()

    def _payload(self):
        r = self.client.get(f'/api/channel-groups/{self.gid}/detail-rows')
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def _rows(self):
        return {row['channel_id']: row for row in self._payload()['rows']}

    def _strategy(self, value):
        r = self.client.post(f'/api/channel-groups/{self.gid}/format-strategy',
                             json={'strategy': value})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    def test_the_diverging_member_is_flagged_with_no_lock_in_force(self):
        """The whole finding: `highest_score` writes no lock, so nothing is filtered and
        `format_blocked` is false on every row - but the 1080p member still cannot be
        failed over to once a run opens at the lead's 720p (§5.1)."""
        self._measure()
        self._strategy('highest_score')
        rows = self._rows()
        self.assertFalse(rows[self.other_id]['format_blocked'],
                         'no lock exists, so nothing may claim the lock filtered it')
        self.assertTrue(rows[self.other_id]['mismatch'])
        self.assertFalse(rows[self.lead_id]['mismatch'],
                         'the reference IS the lead format, so the lead is never an outlier')

    def test_an_untested_member_is_never_flagged(self):
        """Unknown is not proven-different (§5.1) - it stays eligible for failover, so
        dimming it would claim something the app does not know."""
        self._measure()
        self._strategy('highest_score')
        self.assertFalse(self._rows()[self.untested_id]['mismatch'])

    def test_best_format_known_gates_the_whole_surface(self):
        """`effective_score()` gives an untested channel UNSCORED_NEUTRAL, so an untested
        member can lead the ranking - and a run starting there pins to whatever it turns out
        to deliver, which may be neither the displayed reference nor anything the page
        predicted. With no format for the lead there is nothing for the pin to be."""
        self._strategy('highest_score')
        w = self._payload()['warnings']
        self.assertFalse(w['best_format_known'], 'nothing is measured yet')

        self._measure()
        self.assertTrue(self._payload()['warnings']['best_format_known'])

    def test_the_match_count_is_counted_against_the_same_reference(self):
        """The Group format chip's tally and the dimmed rows read one number, so they
        cannot disagree about who is under the format the page displays."""
        self._measure()
        self._strategy('highest_score')
        payload = self._payload()
        w = payload['warnings']
        self.assertEqual(payload['reference_label'], '1280x720 @ 60')
        self.assertEqual(w['recording_count'], 3)
        # The lead matches; the 1080p member does not; the untested one has no format to
        # match with, so it is outside the count without being an outlier.
        self.assertEqual(w['format_match_count'], 1)

    def test_the_match_count_is_none_with_no_reference(self):
        """Nothing measured means no reference, and a tally against nothing is a number the
        user cannot explain."""
        self._strategy('highest_score')
        self.assertIsNone(self._payload()['warnings']['format_match_count'])

    def test_a_locked_group_still_counts_and_still_blocks(self):
        """The loud path is untouched: with a lock the row carries `format_blocked` and
        16.1's amber pill, and the tally counts against the lock."""
        self._measure()
        self._strategy('manual')
        r = self.client.post(f'/api/channel-groups/{self.gid}/format',
                             json={'resolution': '1280x720', 'fps': 60})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        rows = self._rows()
        self.assertTrue(rows[self.other_id]['format_blocked'])
        self.assertEqual(self._payload()['warnings']['format_match_count'], 1)


class FloatingFormatRenderingTests(unittest.TestCase):
    """The client half of `dev/changelog/765`. Source assertions, in this file's existing
    style: jsdom is not wired up for group-detail.js, and the dim is a CSS class whose
    effect only exists in a real browser."""

    def test_the_quiet_pill_is_not_the_loud_one(self):
        """16.1's amber pill promises "It will not be used until it matches" - an
        enforcement that is not happening without a lock. One label on two meanings is the
        one-flag-one-meaning defect class."""
        js = _read('static/js/group-detail.js')
        warn = js[js.index('function rowWarnings(r)'):js.index('const rowDims =')]
        self.assertIn("pill: 'different format'", warn)
        self.assertIn('note: true', warn)
        # The loud pill stays a b-warn badge and the quiet one never becomes one.
        # Three of the format and monitoring pills, one for a channel no subscription lists
        # (dev/changelog/2047).
        self.assertEqual(warn.count("cls: 'b-warn'"), 4)

    def test_the_quiet_pill_renders_as_a_note_not_a_badge(self):
        js = _read('static/js/group-detail.js')
        flags = js[js.index('function rowFlags(r)'):js.index('function nameCell(r')]
        self.assertIn('gd-note tip-plain', flags)
        self.assertIn('badge ${w.cls} gd-offpill', flags)

    def test_both_renderers_dim_from_one_reader(self):
        """The desktop row and the phone card must not dim different members. One table is
        both since dev/changelog/1968, so one name cell reads the one reader."""
        js = _read('static/js/group-detail.js')
        self.assertEqual(js.count('const dim = rowDims(r);'), 1)
        self.assertEqual(js.count('const rowDims = (r) =>'), 1)

    def test_both_renderers_build_their_flags_from_one_authority(self):
        js = _read('static/js/group-detail.js')
        self.assertEqual(js.count('function rowFlags(r)'), 1)
        # One gatherer over it (dev/changelog/1893); since dev/changelog/1968 the name cell is
        # the phone's card too, so it is the one drawing that asks it.
        self.assertEqual(js.count('function warningFlags('), 1)
        gather = js[js.index('function warningFlags('):js.index('function quietNotes(')]
        self.assertIn('rowFlags(x)', gather)
        name_cell = js[js.index('function nameCell(r'):js.index('function dupNote(')]
        self.assertIn('warningFlags(r, stream)', name_cell)
        self.assertNotIn('function cardFlags(', js)
        self.assertEqual(len(re.findall(r'(?<!function )rowFlags\(', js)), 1,
                         'a drawing that reads rowFlags() itself is a second authority')

    def test_the_predicate_carries_all_three_honesty_gates(self):
        """Each is a case where the page would otherwise state something it cannot know:
        an unmeasured lead, a lock that owns the row, and a bypassed lock (§15.2)."""
        js = _read('static/js/group-detail.js')
        fn = js[js.index('function floatingMismatch(r)'):js.index('// Everything questionable')]
        self.assertIn('WARN.best_format_known', fn)
        self.assertIn('!r.format_blocked', fn)
        self.assertIn('!WARN.format_override', fn)
        self.assertIn('WARN.is_source', fn)

    def test_there_is_no_mixed_format_banner(self):
        """A group of several formats is the default shape of a group (§7), and the override
        banner already says when the pinned format leaves nothing to record from, so the mixed
        banner only said what the Format column shows (dev/changelog/2199)."""
        js = _read('static/js/group-detail.js')
        self.assertNotIn('gd-format-banner', js)
        self.assertNotIn('Mixed video format', js)
        self.assertNotIn('gd-format-banner', _read('templates/channels/group_detail.html'))

    def test_the_chip_states_how_many_members_match(self):
        """The rows dim one at a time and a group this size is scrolled, so without the
        count the page states a format and leaves the reader to tally who is under it."""
        js = _read('static/js/group-detail.js')
        self.assertIn('WARN.format_match_count', js)
        self.assertIn('of ${WARN.recording_count} match', js)


class WarningMuteTests(unittest.TestCase):
    """§16.2: every banner is mutable per group, recorded, and re-armable."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            ch = make_channel(acct, name='FS1 A')
            self.gid = make_group('FS1', members=[ch], recording=True).id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _post(self, warnings):
        return self.client.post(f'/api/channel-groups/{self.gid}/warnings',
                                json={'warnings': warnings})

    def _muted(self):
        return self.client.get(
            f'/api/channel-groups/{self.gid}/detail-rows').get_json()['warnings']['muted']

    def test_hiding_and_re_arming_round_trip(self):
        """"Hide this warning" must not be a one-way door - Settings > Warnings is the
        re-entry point, and it posts through this same route."""
        self.assertEqual(self._muted(), [])
        r = self._post({'unmonitored': False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['muted'], ['unmonitored'])
        self.assertEqual(self._muted(), ['unmonitored'])

        r = self._post({'unmonitored': True})
        self.assertEqual(r.get_json()['muted'], [])
        self.assertEqual(self._muted(), [])

    def test_a_kind_not_sent_is_left_alone(self):
        """The banner's own Hide button posts a single-entry map. Treating an absent kind
        as re-armed would let hiding one warning silently un-hide another."""
        self._post({'unmonitored': False, 'epg': False})
        self._post({'override': False})
        self.assertEqual(self._muted(), ['epg', 'override', 'unmonitored'])

    def test_the_value_is_what_the_user_sees_not_what_is_stored(self):
        """The switch reads "shown"; the column stores "muted". The flip happens in the
        route, because a UI that has to remember to invert a boolean will forget."""
        self._post({'epg': False})
        self.assertEqual(self._muted(), ['epg'])

    def test_an_unknown_kind_is_a_400(self):
        """Enforcement lives server-side, never in whichever control happened to post."""
        self.assertEqual(self._post({'bogus': False}).status_code, 400)
        r = self.client.post(f'/api/channel-groups/{self.gid}/warnings', json={})
        self.assertEqual(r.status_code, 400)

    def test_every_move_writes_its_own_event(self):
        """§4.5: a warning cannot go quiet without the group's Activity Timeline saying who
        silenced it and when. A no-op writes nothing - a switch that did not move is not
        something that happened."""
        from app.database import GROUP_WARNING_MUTED
        self._post({'unmonitored': False})
        self._post({'unmonitored': False})       # no-op
        self._post({'unmonitored': True})
        with self.app.app_context():
            evs = (ChannelGroupEvent.query
                   .filter_by(group_id=self.gid, event_type=GROUP_WARNING_MUTED)
                   .order_by(ChannelGroupEvent.id).all())
            self.assertEqual(len(evs), 2)
            self.assertIn('hidden', evs[0].detail)
            self.assertIn('turned back on', evs[1].detail)

    def test_the_mute_dies_with_the_group(self):
        """It is a column, not a UserPref keyed on group id - so teardown is free rather
        than something delete_group has to remember (CLAUDE.md teardown rule)."""
        from app.database import ChannelGroup
        self._post({'unmonitored': False})
        r = self.client.post(f'/api/channel-groups/{self.gid}/delete')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        with self.app.app_context():
            self.assertIsNone(db.session.get(ChannelGroup, self.gid))

    def test_the_unmonitored_banner_is_mutable_too(self):
        """§16.2 held this one back until dev/changelog/1048, on the reasoning that nobody
        chooses to leave members unmonitored. Leaving them off every recurring check is a
        setup a user can choose deliberately, so it takes the same Hide as the other
        three."""
        from app.database import GROUP_WARNING_MUTED
        r = self._post({'unmonitored': False})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()['muted'], ['unmonitored'])
        self.assertEqual(self._muted(), ['unmonitored'])
        with self.app.app_context():
            ev = (ChannelGroupEvent.query
                  .filter_by(group_id=self.gid, event_type=GROUP_WARNING_MUTED)
                  .order_by(ChannelGroupEvent.id.desc()).first())
        self.assertIn('health check', ev.detail,
                      'the timeline names which warning went quiet, not just that one did')
        self.assertEqual(self._post({'unmonitored': True}).get_json()['muted'], [])

    def test_the_system_group_has_nothing_to_hide(self):
        from app.database import ChannelGroup
        with self.app.app_context():
            sid = ChannelGroup.query.filter_by(is_system=True).first().id
        r = self.client.post(f'/api/channel-groups/{sid}/warnings',
                             json={'warnings': {'format': False}})
        self.assertEqual(r.status_code, 400)


class StrategyControlMarkupTests(unittest.TestCase):
    """The control itself, and the regions its banners render into."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.app.config['WTF_CSRF_ENABLED'] = False
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            ch = make_channel(acct, name='FS1 A')
            self.gid = make_group('FS1', members=[ch], recording=False).id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def test_the_page_carries_every_banner_region(self):
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        for region in ('gd-banner-explainer', 'gd-override-banner',
                       'gd-epg-banner', 'gd-nowinner-banner'):
            self.assertIn(f'id="{region}"', html)

    def test_saved_filters_are_offered_from_the_one_list(self):
        """A group's page offers the filters saved on any group's page, from one user pref,
        the way Recordings does (dev/changelog/2199)."""
        import json
        from app.database import UserPref
        with self.app.app_context():
            db.session.add(UserPref(key='group_saved_filters',
                                    value=json.dumps([{'name': 'Recording', 'sel': {'rec': ['on']}}])))
            db.session.commit()
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        self.assertIn('id="gd-saved-chip"', html)
        boot = html[html.index('id="gd-saved-filters">') + len('id="gd-saved-filters">'):]
        boot = json.loads(boot[:boot.index('</script>')])
        self.assertEqual(boot['key'], 'group_saved_filters')
        self.assertEqual(boot['list'][0]['name'], 'Recording')

    def test_banner_regions_start_empty(self):
        """Server-rendered initial state must equal the "nothing active" state. The gating
        reads live participation switches and a live lock, so a Jinja copy would go stale
        the moment a switch is clicked."""
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        self.assertIn('id="gd-banner-explainer" style="display:none;"></div>', html)
        self.assertIn('id="gd-nowinner-banner" style="display:none;"></div>', html)

    def test_the_explainer_sits_above_the_stack_it_explains(self):
        """DESIGN-channel-groups-model.md:1108: the explainer is one region above the
        banner stack, not repeated inside each mutable banner - regression for the
        group-model-rebuild-review finding that it was appended into three banners at
        once (dev/changelog/850)."""
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        self.assertLess(html.index('id="gd-banner-explainer"'), html.index('id="gd-override-banner"'))
        js = _read('static/js/group-detail.js')
        fn = js[js.index('function renderBanners()'):js.index('function muteWarning(')]
        self.assertEqual(fn.count('bannerNote()'), 1,
                          'bannerNote() must be called exactly once, into the shared region')
        self.assertIn("set('gd-banner-explainer'", fn)

    def test_the_page_ships_the_banner_facts_to_the_renderer(self):
        html = self.client.get(f'/channel-groups/{self.gid}').get_data(as_text=True)
        self.assertIn('warnings:', html)

    def test_all_eight_strategies_are_offered_with_help_text(self):
        """§4.4. Every value ships with one plain sentence, not just `balanced` - a setting
        whose owner cannot say what it does is a number the user cannot explain."""
        js = _read('static/js/format-plan.js')
        block = js[js.index('const GROUP_FORMAT_STRATEGIES'):js.index('function groupStrategyLabel')]
        for value in ('highest_score', 'highest_bitrate', 'highest_resolution',
                      'most_channels', 'balanced', 'manual', 'unmanaged'):
            self.assertIn(f"'{value}'", block)
        self.assertNotIn("'health_check_only'", block, 'retired in dev/changelog/1077')
        # Three columns per entry: key, dropdown label, one sentence of help.
        self.assertEqual(block.count('],\n'), 7)

    def test_the_strategy_list_matches_the_server(self):
        """A value the client offers that the server refuses is a dropdown entry that 400s."""
        from app.database import GROUP_FORMAT_STRATEGIES
        js = _read('static/js/format-plan.js')
        block = js[js.index('const GROUP_FORMAT_STRATEGIES'):js.index('function groupStrategyLabel')]
        for value in GROUP_FORMAT_STRATEGIES:
            self.assertIn(f"['{value}'", block)

    def test_the_dead_auto_disable_control_is_gone(self):
        """It read a payload key deleted in dev/changelog/741 (so it always painted Off)
        and posted to a route deleted in the same change, which 404'd the whole Save."""
        js = _read('static/js/group-detail.js')
        self.assertNotIn('gd-autodis', js)
        self.assertNotIn("api('auto-disable')", js)
        self.assertNotIn('auto_disable', js)

    def test_the_settings_chip_says_where_the_format_came_from(self):
        """A format the strategy chose overnight and a format the user pinned look
        identical otherwise, and only one of them will still be there tomorrow."""
        js = _read('static/js/group-detail.js')
        for origin in ('pinned by you', 'not enforced', 'selected automatically by',
                       'follows the healthiest member'):
            self.assertIn(origin, js)

    def test_the_banners_render_from_one_updater_called_on_refresh(self):
        """One updater per DOM region: moving a Recording switch changes who is
        format-blocked, so the banners are re-decided on the same refresh the table is."""
        js = _read('static/js/group-detail.js')
        refresh = js[js.index('function refreshRows()'):js.index('function updateHero(')]
        self.assertIn('WARN = data.warnings', refresh)
        self.assertIn('renderBanners()', refresh)
        self.assertEqual(js.count('function renderBanners()'), 1)

    def test_every_banner_button_resolves_to_a_handler(self):
        """A banner exists to be acted on, so an action it offers that nothing implements is
        worse than one it does not offer - §16.1 refuses a dead knob one control down, and the
        approved mockup left "Review members" as a placeholder toast because a mockup has no
        member list to filter. Found by the browser pass, which noticed the button was missing
        from the shipped banner entirely (dev/changelog/756)."""
        js = _read('static/js/group-detail.js')
        banners = js[js.index('function renderBanners()'):js.index('function muteWarning(')]
        offered = set(re.findall(r'data-act="([a-z-]+)"', banners))
        self.assertIn('review-members', offered, 'the members-naming banners must open them')
        dispatch = js[js.index('function pageAction(act, el)'):]
        for act in offered:
            self.assertIn(f"case '{act}':", dispatch, f'banner offers {act} with no handler')

    def test_review_members_filters_to_the_set_the_banners_count(self):
        """Every §16 banner counts the RECORDING-ENABLED members, so the button that puts them
        in front of you has to show that same set - a different one would answer a question the
        banner did not ask."""
        js = _read('static/js/group-detail.js')
        fn = js[js.index('function reviewMembers('):js.index('function muteWarning(')]
        self.assertIn("filterBar.toggle('rec', 'on')", fn)
        # Replaces what was filtered rather than intersecting with it: the banner names one
        # set, so the list has to end up showing that set and not what is left after some
        # filter from earlier also applies.
        self.assertIn('filterBar.clear()', fn)
        self.assertLess(fn.index('filterBar.clear()'), fn.index("filterBar.toggle('rec', 'on')"))
        # apply(), so the chip row, the phone's count and the list are all redrawn: since
        # dev/changelog/758 the drawing is chosen by the breakpoint, and moving the state
        # without redrawing would leave a phone showing the unfiltered card list under a
        # banner claiming it had been filtered.
        self.assertIn('filterBar.apply()', fn)
        self.assertIn('scrollIntoView', fn)

    def test_a_running_health_check_is_not_painted_the_recording_red(self):
        """§17.1 group C. `.b-live` is the recording red; a check doing its job is not an
        alarm."""
        css = _read('static/css/style.css')
        self.assertIn('.b-running {', css)
        for tpl in ('templates/channels/group_detail.html', 'templates/channels/groups.html',
                    'templates/channels/detail.html'):
            html = _read(tpl)
            self.assertNotIn("b-live'", html)
            self.assertNotIn('badge b-live"', html)

    def test_every_class_the_port_authored_has_a_rule(self):
        """An undefined custom property or class fails silently, which has shipped two
        invisible-UI bugs. `.cg-auto-details` had callers in two shipped JS files and a
        rule in none."""
        css = _read('static/css/style.css')
        for cls in ('.b-running', '.gd-strategy-help', '.gd-bannote', '.notice-banner-acts',
                    '.cg-auto-details'):
            self.assertIn(f'{cls} ', css, f'{cls} is used but has no rule')


class GuideInvariantPageTests(unittest.TestCase):
    """§15 and §14.1's client half (`dev/changelog/757`). The routes enforce; these hold
    the page to naming what happened rather than letting a knob slide silently."""

    def test_every_gated_path_reads_the_one_error_handler(self):
        """The single switch, the bulk switch, the removal and the dedup submit are four
        ways into the same refusal, and a fifth wording of it is a fifth chance to describe
        the same action differently. All four go through handleInvariantError()."""
        js = _read('static/js/group-detail.js')
        self.assertEqual(1, js.count('function handleInvariantError('))
        self.assertEqual(1, js.count('function confirmLastMember('))
        for fn, end in (('function changePart(', 'function bulkPart('),
                        ('function bulkPart(', '── Bulk selection'),
                        ('function removeMembers(', 'function removeSelected('),
                        ('function submitDedup(', 'function openDedup()')):
            body = js[js.index(fn):js.index(end)]
            self.assertIn('handleInvariantError(', body,
                          f'{fn} can empty the recording-enabled set without the dialog')

    def test_the_retry_carries_the_confirm_the_server_asked_for(self):
        """A retry that dropped `confirm` would loop on the same 409 forever, which reads
        to the user as a control that does nothing."""
        js = _read('static/js/group-detail.js')
        for call in ('changePart(cid, which, on, true)', 'bulkPart(which, on, true)',
                     'removeMembers(rows, true)', 'submitDedup(removals, transfer, true)'):
            self.assertIn(call, js, f'{call} is how that path re-submits after the confirm')

    def test_the_guide_button_opens_the_walkthrough_rather_than_refusing(self):
        """§14.1: the guide button on a health-check-only group asks the format question
        and then does what was clicked. It is a trigger, not a veto."""
        js = _read('static/js/group-detail.js')
        case = js[js.index("case 'guide-toggle':"):js.index("case 'walkthrough':")]
        self.assertIn('needsPromotion()', case)
        self.assertIn("openWalkthrough('guide')", case)
        self.assertIn('handleInvariantError(', case,
                      'and the server refusal still has to reach a dialog')

    def test_the_first_recording_switch_triggers_the_walkthrough(self):
        js = _read('static/js/group-detail.js')
        change = js[js.index('function changePart('):js.index('function bulkPart(')]
        self.assertIn("openWalkthrough('member', [cid])", change)
        bulk = js[js.index('function bulkPart('):js.index('── Bulk selection')]
        self.assertIn("openWalkthrough('bulk', ids)", bulk,
                      'the bulk action is the same trigger reached from a selection')

    def test_the_walkthrough_submits_one_request(self):
        """Four endpoints behind a Promise.all is how dev/changelog/756's Save silently
        discarded three writes, and a half-promoted group is a genuinely bad state."""
        # The file's own header explains why, so the scan is of the CODE only - a comment
        # naming the rejected shape is not the rejected shape.
        js = _read('static/js/group-promote-modal.js')
        code = js[js.index('function openPromoteModal('):]
        self.assertEqual(1, code.count('jsonFetch('),
                         'the promotion is one call, not one per decision')
        self.assertIn('/promote`', code)
        self.assertNotIn('Promise.all', code)

    def test_the_walkthrough_reads_the_servers_bucket_table(self):
        """A mockup with no server had to reimplement the bucket engine in JS. Here that
        would be a second answer to "which format wins" for the user to catch disagreeing
        with the first."""
        js = _read('static/js/group-promote-modal.js')
        for helper in ('fetchFormatPlan(', 'formatPlanEntry(', 'formatPlanTable(',
                       'formatPlanSummary(', 'GROUP_FORMAT_STRATEGIES'):
            self.assertIn(helper, js, f'{helper} is format-plan.js\'s, not a local copy')

    def test_the_walkthrough_preselects_the_stored_strategy(self):
        """A group that was promoted, had its last recording member switched off, and is
        being promoted again lands where it was (dev/changelog/1077). The page hands the
        stored value in; the dialog does not restart from the default."""
        js = _read('static/js/group-promote-modal.js')
        self.assertIn("strategy: opts.strategy || 'highest_score'", js)
        page = _read('static/js/group-detail.js')
        fn = page[page.index('function openWalkthrough('):page.index('function needsPromotion(') if page.index('function needsPromotion(') > page.index('function openWalkthrough(') else page.index('function openWalkthrough(') + 800]
        self.assertIn('strategy: strategyValue()', fn)

    def test_the_walkthrough_names_the_combination_not_each_half(self):
        """§14.1: "record from all" plus "stop checking the unmatched" is one bad outcome,
        and a user reading either half alone cannot see it."""
        js = _read('static/js/group-promote-modal.js')
        self.assertIn("state.enable === 'all' && state.unmatched === 'stop'", js)
        self.assertIn('without being monitored', js)

    def test_the_walkthrough_is_loaded_by_the_page(self):
        html = _read('templates/channels/group_detail.html')
        self.assertIn('js/group-promote-modal.js', html)
        self.assertLess(html.index('js/format-plan.js'), html.index('js/group-promote-modal.js'),
                        'it renders with format-plan.js\'s helpers')

    def test_the_broken_guide_banner_is_not_mutable(self):
        """§16.2: hiding a warning about a configuration you accepted is reasonable;
        hiding the explanation for why the thing is not working is not."""
        js = _read('static/js/group-detail.js')
        banners = js[js.index('function renderBanners()'):js.index('function reviewMembers(')]
        broken = banners[banners.index("if (WARN.guide_broken)"):banners.index("set('gd-broken-banner'")]
        self.assertNotIn('muteBtn(', broken)
        self.assertIn("data-act=\"walkthrough\"", broken, 'it offers the fix')
        self.assertIn("data-act=\"guide-toggle\"", broken, 'and the other way out')

    def test_the_unmonitored_banner_moved_off_the_template(self):
        """It was server-rendered, so it went on claiming a member was unmonitored after
        its Health check switch was turned back on, until the page was reloaded
        (handed forward by dev/changelog/756)."""
        html = _read('templates/channels/group_detail.html')
        self.assertNotIn('payload.unmonitored_count', html,
                         'a Jinja copy goes stale the moment a switch is clicked')
        self.assertIn('id="gd-unmonitored-banner"', html)
        js = _read('static/js/group-detail.js')
        self.assertIn("set('gd-unmonitored-banner'", js)
        self.assertIn('WARN.unmonitored_count', js)

    def test_the_unmonitored_banner_carries_the_same_hide_as_the_other_three(self):
        """dev/changelog/1048: hidden per group like the mixed-format, EPG and override
        banners, through the one muteBtn() rather than a control of its own."""
        js = _read('static/js/group-detail.js')
        banners = js[js.index('function renderBanners()'):js.index('function reviewMembers(')]
        unmon = banners[banners.index('const un = WARN.unmonitored_count'):
                        banners.index("set('gd-unmonitored-banner'")]
        self.assertIn("!muted.has('unmonitored')", unmon,
                      'hiding it has to actually suppress the banner')
        self.assertIn("muteBtn('unmonitored'", unmon)

    def test_the_no_winner_banner_did_not_move_with_it(self):
        """The other banner §16.2 holds back. It names a reason the group cannot produce
        the file its settings promise, which nobody chose and nobody may hide."""
        js = _read('static/js/group-detail.js')
        banners = js[js.index('function renderBanners()'):js.index('function reviewMembers(')]
        nowinner = banners[banners.index('if (WARN.no_winner)'):
                           banners.index("const nw = byId('gd-nowinner-banner')")]
        self.assertNotIn('muteBtn(', nowinner)

    def test_every_mutable_kind_has_a_settings_row(self):
        """Settings > Warnings is the only way back from a Hide, so a kind the banners can
        mute and this block does not list would be a one-way door. The tuple is the
        authority; WARN_SETTINGS is the copy."""
        from app.database import GROUP_WARNING_KINDS
        js = _read('static/js/group-detail.js')
        block = js[js.index('const WARN_SETTINGS = ['):js.index('function muteBtn(')]
        for kind in GROUP_WARNING_KINDS:
            self.assertIn(f"['{kind}',", block, f'{kind} cannot be turned back on')

    def test_the_clone_screen_never_offers_the_guide(self):
        """A copy's members take the model defaults, so Recording is off on every one of
        them and a guide row would have nothing behind it at the moment of creation."""
        js = _read('static/js/create-group-modal.js')
        self.assertNotIn('cg-guide', js, 'the switch is gone, not merely defaulted off')
        self.assertIn('in_guide: false', js)

    def test_creating_a_group_from_a_selection_offers_its_health_check(self):
        """§14: a group is created as a health check. Every format strategy answers "run a
        check first" until one has, so the schedule is offered in the same flow rather than
        left as a second trip to the group page.

        That chain moved out of group-modal.js and into the group-create flow, which is now
        the channel search's create path (dev/changelog/831) - the check is its last screen
        rather than something offered after the group already exists."""
        js = _read('static/js/group-create-flow.js')
        self.assertIn('openCreateCheckModal(', js)
        search = _read('static/js/channel-search.js')
        self.assertIn('openGroupCreateFlow(', search, 'the Browse tab opens it')
        self.assertIn('checkOpts:', search, 'and supplies what that last screen needs')

    def test_the_group_modal_no_longer_carries_a_second_create_then_check_chain(self):
        """It had one for the channel search's old create path. That path is the flow now,
        and a second implementation of "create, then offer a check" is exactly the pair of
        diverging copies the shared modals exist to prevent."""
        js = _read('static/js/group-modal.js')
        self.assertNotIn('checkOpts', js)
        self.assertNotIn('openCreateCheckModal', js)


class GroupPageLayoutTests(unittest.TestCase):
    """A group's page as mockup 88 draws it, built to `design/standard.md` (dev/changelog/1968).

    It replaced the page of dev/changelog/758's phone port, whose second renderer (a card per
    channel), sheets and cloned bottom bar are gone: the table IS the phone's cards (.pcard),
    so the list has one renderer and one updater. jsdom computes no layout, so how it looks at
    375, 844, 1440 and 2560 is the browser pass's job; what is asserted here is the structure
    that makes it, each a decision a careless edit would quietly undo."""

    def setUp(self):
        self.js = _read('static/js/group-detail.js')
        self.css = _read('static/css/style.css')
        self.tpl = _read('templates/channels/group_detail.html')
        self.card = _read('templates/channels/_check_channels_card.html')
        self.live = _read('templates/channels/_check_live.html')
        self.game = _read('templates/sports_game_check.html')

    def _fn(self, start, end):
        return self.js[self.js.index(start):self.js.index(end, self.js.index(start))]

    # ── The frame ────────────────────────────────────────────────────────────

    def test_the_header_is_the_shared_page_head_with_the_groups_name(self):
        self.assertIn('{% call m.page_head(group.name,', self.tpl)
        self.assertNotIn('class="gd-head"', self.tpl)
        self.assertNotIn('class="gd-actionbar"', self.tpl)
        # The one main action stays the enumerated bar_state's (dev/changelog/1076).
        acts = self.tpl[self.tpl.index('id="gd-inline-actions"'):self.tpl.index('id="gd-kebab"')]
        self.assertIn("bar_state == 'running'", acts)
        self.assertIn('data-act="force-cancel"', acts)

    def test_the_page_is_four_tabs_each_with_its_own_address(self):
        for tab in ('channels', 'whatson', 'activity', 'settings'):
            self.assertIn(f'data-tab="{tab}"', self.tpl, tab)
            self.assertIn(f'data-tab-panel="{tab}"', self.tpl, tab)
        self.assertIn("param: 'tab'", self.js)
        # A page link inside a tab keeps the tab.
        self.assertIn("?tab=activity&timeline_per_page=", self.tpl)

    def test_the_groups_warnings_sit_under_its_header_and_above_its_tabs(self):
        head = self.tpl.index('{% call m.page_head(')
        banner = self.tpl.index('id="gd-override-banner"')
        tabs = self.tpl.index('id="gd-tabs"')
        self.assertLess(head, banner)
        self.assertLess(banner, tabs)

    def test_the_big_numbers_have_one_updater(self):
        self.assertIn('<div class="stat-row row-4" id="gd-stats" data-section="stats"></div>', self.tpl)
        self.assertEqual(self.js.count("byId('gd-stats')"), 1)
        self.assertIn('renderStats();', self._fn('  function renderList() {', '\n  }\n'))

    def test_the_health_check_card_carries_the_status_and_its_live_message(self):
        card = self.tpl[self.tpl.index('data-section="check"'):self.tpl.index('data-section="format"')]
        self.assertIn('id="gd-status-badge"', card)
        self.assertIn('id="gd-check-msg"', card)
        self.assertIn('id="gd-sum-track"', card)
        self.assertIn("byId('gd-check-msg')", self._fn('function updateActionBarMsg(isMine)', 'function updateLog('))

    def test_the_phones_bottom_bar_is_gone_from_both_pages(self):
        for name, tpl in (('group', self.tpl), ('game', self.game)):
            self.assertNotIn('gd-bottombar', tpl, name)
            self.assertNotIn('mobile-actbar', tpl, name)
            self.assertNotIn('gm-botpad', tpl, name)
        self.assertNotIn('IntersectionObserver', self.js)

    def test_a_games_page_wears_the_same_header_and_cards(self):
        self.assertIn('{% call page_head(game,', self.game)
        self.assertNotIn('class="gd-head"', self.game)
        self.assertIn('id="gd-check-msg"', self.game)
        self.assertIn('id="gd-status-badge"', self.game)

    def test_a_running_check_is_a_card_that_stacks_on_a_phone(self):
        self.assertIn('class="card gd-hero"', self.live)
        self.assertIn('.gd-hero .hero-stats-row { display: grid; grid-template-columns: repeat(6,', self.css)
        self.assertIn('.gd-hero .hero-stats-row { grid-template-columns: repeat(2,', self.css)

    # ── The list ─────────────────────────────────────────────────────────────

    def test_one_table_is_the_list_at_every_width(self):
        self.assertIn('<table class="tbl pcard cards-under-900 gd-table">', self.card)
        for gone in ('id="gd-list"', "'gd-list'", 'gm-card', 'gm-copies', 'gd-phonebar', 'cards-for-room'):
            self.assertNotIn(gone, self.card, gone)
            self.assertNotIn(gone, self.js, gone)
        for gone in ('function renderCards', 'function memberCard', 'function openSort',
                     'function openFilters', 'function openBulkSheet', 'function openOverflow'):
            self.assertNotIn(gone, self.js, gone)

    def test_each_cell_says_where_it_goes_on_a_phone(self):
        for cell in ('row-lead pc-lead', 'row-main pc-main', 'row-menu pc-menu', 'pc-chips pc-only', 'pc-open'):
            self.assertIn(cell, self.js, cell)

    def test_a_row_opens_from_its_name_and_has_no_caret(self):
        link = self._fn('const nameLink = ', ';\n')
        self.assertIn('data-expand=', link)
        self.assertIn('href="/channels/', link, 'a middle-click still opens the channel')
        self.assertNotIn('gd-caret', self.js)
        self.assertNotIn("k: 'caret'", self.js)

    def test_an_opened_row_offers_test_preview_and_the_channel_page(self):
        acts = self._fn('  function openActs(st) {', '\n  }\n')
        self.assertIn("'retest'", acts)
        self.assertIn('data-openact="preview"', acts)
        self.assertIn('Channel page', acts)
        self.assertIn('return openActs(st) + copiesBlock(st)', self.js)

    def test_the_rows_menu_stands_apart_from_the_last_column(self):
        self.assertIn('<td class="row-menu pc-menu"><button', self.js)
        self.assertIn('.tbl td.row-menu { width: 1%; padding-left: 20px;', self.css)
        self.assertNotIn('>Details</a>', self._fn("      case 'acts':", "      default:"))

    def test_a_row_neither_switch_is_on_for_is_dimmed_never_hidden(self):
        self.assertIn("streamOff(st) ? ' row-off' : ''", self.js)
        self.assertIn('.gd-table tr.row-off > td { opacity:', self.css)

    def test_columns_and_sort_are_the_shared_parts(self):
        self.assertIn('createColumnPicker({', self.js)
        self.assertNotIn('function buildColMenu', self.js)
        self.assertIn('createSortMenu({', self.js)
        self.assertIn("sortMenu.set(sortTh.dataset.sort)", self.js)
        for script in ('js/column-picker.js', 'js/sort-menu.js'):
            self.assertIn(script, self.tpl, script)
            self.assertIn(script, self.game, script)

    def test_the_starting_columns_fit_1440_with_status_off(self):
        from app.routes.channel_groups import GROUP_DETAIL_COLUMNS, GROUP_DETAIL_COLUMNS_OFF
        self.assertIn('status', GROUP_DETAIL_COLUMNS_OFF)
        self.assertIn('shot', GROUP_DETAIL_COLUMNS_OFF)
        self.assertEqual(GROUP_DETAIL_COLUMNS['check'][0], 'account')

    def test_the_bulk_bar_is_the_shared_one_and_floats_under_the_top_bar(self):
        self.assertIn('<div class="bulk-bar" id="gd-bulk" hidden>', self.card)
        rule = self.css[self.css.index('.bulk-bar {'):]
        rule = rule[:rule.index('}')]
        self.assertIn('position: sticky; top: var(--sticky-top);', rule)
        self.assertNotIn('gd-bulkbar', self.card)
        self.assertNotIn('em-bulkbar', _read('static/js/epg-manager-page.js'))

    def test_one_visibility_store_serves_columns_and_fields(self):
        self.assertIn('const fieldOn = (k) => colPicker.isOn(k);', self.js)
        fields = self._fn('  function renderFieldsMenu() {', '\n  }\n')
        self.assertIn('PICKABLE_FIELDS()', fields)
        self.assertIn('fieldOn(k)', fields)

    def test_there_is_no_select_mode(self):
        """The tick box is always there on a computer and on a phone; a Select chip that had
        to be pressed first was one more step to a bulk action (dev/changelog/2199)."""
        self.assertNotIn('setSelecting', self.js)
        self.assertNotIn('gd-chip-select', self.card)

    def test_the_breakpoint_is_util_jss_one_media_query(self):
        self.assertNotIn('matchMedia(', self.js)
        self.assertIn('MOBILE_MQ.addEventListener', self.js)

    def test_the_search_box_is_not_duplicated(self):
        self.assertEqual(self.card.count('id="gd-search"'), 1)

    def test_a_channel_being_tested_does_not_read_as_failed(self):
        """dev/docs/BUGS.md 2026-08-26: the TESTING badge used to be the recording-alarm red,
        so a channel simply being tested looked exactly like one that had failed. It is the
        blue `.b-running` (dev/changelog/816), and the phone card's chip is the same badge."""
        badge_fn = self._fn('function statusBadge(', 'function scoreCell(')
        self.assertIn("if (st === 'TESTING') return '<span class=\"badge b-running\">", badge_fn)
        self.assertNotIn('b-concat', badge_fn)
        self.assertIn('streamStatusBadge(st)', self._fn('  function chipsCell(st) {', '\n  }\n'))

    def test_a_big_number_filters_through_plus_filter(self):
        """No chip row of its own: a big number puts one filter on + Filter, where it shows
        as a chip and comes off like any other (dev/changelog/2199)."""
        self.assertNotIn('quickMatch', self.js)
        self.assertNotIn('gd-quick', self.card)
        self.assertIn('filterBar.toggle(', self._fn('  function showFromTile(', '\n  }\n'))


class RunProgressCountsTests(unittest.TestCase):
    """The tally is the shared authority behind the summary bar, the Groups list's check
    chip and the dashboard widget, so the in-progress row has to be excluded once, there."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        with self.app.app_context():
            acct = make_account()
            self.chans = [make_channel(acct, name=f'CW {i}') for i in range(3)]
            job = make_test_job('Quick test', channels=self.chans, status='RUNNING')
            self.job_id = job.id
            self.cids = [c.id for c in self.chans]
            # Two finished results plus the row the run is sitting on: inserted with the
            # placeholder status the tester gives every test before ffmpeg spawns.
            make_channel_test(self.chans[0], status='COMPLETED', job_id=self.job_id)
            make_channel_test(self.chans[1], status='FAILED', job_id=self.job_id,
                              error_detail='no data received')
            self.open_id = make_channel_test(self.chans[2], status='FAILED',
                                             job_id=self.job_id, test_ended_at=None).id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _counts(self):
        from app.routes.channel_tests import get_job_result_counts
        with self.app.app_context():
            return get_job_result_counts(self.job_id, self.cids)

    def test_the_channel_under_test_is_not_counted_as_a_failure(self):
        """It has produced no result yet - counting its placeholder status reported a
        failure the run had not observed, on the one surface the user watches during a run."""
        c = self._counts()
        self.assertEqual(c['fail_count'], 1)
        self.assertEqual(c['pass_count'], 1)
        self.assertEqual(c['tested_count'], 2)

    def test_it_counts_the_moment_the_test_finishes(self):
        """Excluded means "not yet", never "dropped" - the row lands in the tally as soon
        as _finalize_test stamps it."""
        from app.database import ChannelTest
        with self.app.app_context():
            row = db.session.get(ChannelTest, self.open_id)
            row.status = 'COMPLETED'
            row.test_ended_at = row.test_started_at
            db.session.commit()
        c = self._counts()
        self.assertEqual(c['pass_count'], 2)
        self.assertEqual(c['fail_count'], 1)
        self.assertEqual(c['tested_count'], 3)

    def test_a_warned_result_still_reads_as_tested(self):
        """Guards the exclusion against being written as a status filter: a finished row
        carrying an error_detail is a warn, and warns are results."""
        from app.database import ChannelTest
        with self.app.app_context():
            row = db.session.get(ChannelTest, self.open_id)
            row.status = 'COMPLETED'
            row.error_detail = 'Low bitrate'
            row.test_ended_at = row.test_started_at
            db.session.commit()
        c = self._counts()
        self.assertEqual(c['warn_count'], 1)
        self.assertEqual(c['tested_count'], 3)


class RunProgressBarTests(unittest.TestCase):
    """The status bar's message across a run: what the server renders as its first frame,
    and that the client has an updater to carry it from there."""

    def setUp(self):
        self.t = make_test_app()
        self.app = self.t.app
        self.client = self.app.test_client()
        with self.app.app_context():
            acct = make_account()
            chans = [make_channel(acct, name=f'CW {i}') for i in range(3)]
            job = make_test_job('Quick test', channels=chans, status='RUNNING')
            self.job_id = job.id
            self.gid = job.group_id
            self.first_cid = chans[0].id
            db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def _page_with_status(self, **overrides):
        """Render the page as it looks mid-run. Built by overriding the real idle status
        so a field added to get_status() cannot leave this fixture silently short."""
        from app import channel_tester
        status = channel_tester.get_status()
        status.update(is_running=True, current_job_id=self.job_id,
                      current_channel_id=self.first_cid, current_phase='testing',
                      completed_channels=2, total_channels=10)
        status.update(overrides)
        with patch.object(channel_tester, 'get_status', return_value=status):
            r = self.client.get(f'/channel-groups/{self.gid}')
        self.assertEqual(r.status_code, 200)
        return re.sub(r'\s+', ' ', r.get_data(as_text=True))

    def test_the_bar_names_the_channel_the_run_has_reached(self):
        self.assertIn('Testing channel 3 of 10.', self._page_with_status())

    def test_between_channels_it_says_so_rather_than_naming_the_next_one_early(self):
        """completed_channels has already moved during the wait, so the testing sentence
        would claim a channel the run has not started."""
        html = self._page_with_status(current_phase='waiting')
        self.assertIn('Between channels - 2 of 10 done.', html)
        self.assertNotIn('Testing channel 3 of 10.', html)

    def test_the_message_has_a_live_updater(self):
        """The defect was structural: the region had no updater, so every number in it was
        frozen at page load however long the run went on."""
        js = _read('static/js/group-detail.js')
        fn = js[js.index('function updateActionBarMsg(isMine)'):js.index('function updateLog(')]
        self.assertIn("byId('gd-check-msg')", fn)
        self.assertIn('Testing channel ${s.completed_channels + 1} of ${s.total_channels}.', fn)
        self.assertIn('Between channels - ${s.completed_channels} of ${s.total_channels} done.', fn)
        poll = js[js.index('function pollStatus()'):]
        self.assertIn('updateActionBarMsg(isMine);', poll)

    def test_a_run_that_starts_under_an_open_page_refreshes_the_bar_around_it(self):
        """Only the message has an in-place updater; the badge and the action group are
        server-rendered per job status, so a run beginning under an open page needs the
        same reload the end of a run already takes - and must not take it on a page that
        was opened mid-run, or it reloads forever."""
        js = _read('static/js/group-detail.js')
        poll = js[js.index('function pollStatus()'):]
        # A game's page (dev/changelog/1888) reads its own run from G.running.
        self.assertIn("const ownRunning = isGame ? !!G.running : G.jobStatus === statusVocab('OD_JOB_STATUS').RUNNING;", poll)
        self.assertIn('const justStarted = isMine && !ownRunning;', poll)
        self.assertIn('if ((justFinished || justStarted) && !reloading)', poll)

    def test_the_table_and_its_counts_still_refresh_on_every_tick(self):
        """The rows, the summary bar and the banners all come from refreshRows(), so losing
        that one call freezes the same numbers this change exists to unfreeze - and jsdom is
        not wired up for this module, so nothing else here would notice."""
        js = _read('static/js/group-detail.js')
        poll = js[js.index('function pollStatus()'):]
        # A group's own run refreshes on every tick; a game's only when its run moves on
        # (its rows ask for a search each time, dev/changelog/1888).
        self.assertIn('if ((isMine && (!isGame || mineMoved)) || justFinished || otherMoved) refreshRows();', poll)

    def test_another_runs_tests_refresh_the_rows(self):
        """dev/changelog/1887: a row shows its channel's latest test from any run, so while
        another run is going the rows are re-read each time its test moves on - keyed on the
        test, so a test of another account's copy, or one too short to catch between two
        polls, still moves the next poll."""
        js = _read('static/js/group-detail.js')
        poll = js[js.index('function pollStatus()'):]
        self.assertIn('${s.run_started_at}|${s.current_channel_id}|${s.current_test_started_at}', poll)
        self.assertIn('const otherMoved = otherSig !== otherTestSig;', poll)
        self.assertIn("(ownRunning || otherSig !== null) ? 3000 : 15000", poll)



class SettingsTabAndCustomizeTests(unittest.TestCase):
    """A group's Settings tab is one Settings list, and Customize this page arranges the cards
    in place with a layout per device (design/standard.md 4.4 and 4.14, dev/changelog/1969).

    The tab replaced a chip per setting opening one Settings dialog whose Save posted every
    block and reloaded the page; the modal Customize replaced here stays on the five pages not
    rebuilt yet. What the controls do is driven in jsdom (tests/test_group_detail_page_js.py);
    this holds the structure."""

    def setUp(self):
        self.js = _read('static/js/group-detail.js')
        self.util = _read('static/js/util.js')
        self.css = _read('static/css/style.css')
        self.tpl = _read('templates/channels/group_detail.html')

    def test_the_tab_is_one_settings_list_with_the_view_stamped(self):
        panel = self.tpl[self.tpl.index('data-tab-panel="settings"'):self.tpl.index('id="gd-schedule-fields"')]
        self.assertIn('class="card setlist" id="gd-settings" data-view="{{ settings_view }}"', panel)
        self.assertIn('A change is saved as you make it.', panel)
        self.assertNotIn('gd-setbar', panel)
        self.assertNotIn('Edit settings', panel)

    def test_the_dialog_and_the_chips_are_gone(self):
        for gone in ('openSettingsModal', 'saveSettings', 'renderSettingsBar', 'renderSettingChips(',
                     'deleteBlockHtml', "title: 'Settings'"):
            self.assertNotIn(gone, self.js, gone)

    def test_each_control_saves_through_its_own_route_and_nothing_reloads(self):
        tab = self.js[self.js.index('// ── The Settings tab'):self.js.index('// ── Row + page actions')]
        for route in ("api('format')", "api('format-strategy')", "jobApi('reschedule')", "jobApi('unschedule')",
                      "jobApi('profile')", "api('default-profile')", "api('guide-listings')",
                      "api('warnings')", "api('delete-at')"):
            self.assertIn(route, tab, route)
        self.assertNotIn('location.reload', tab)
        self.assertIn("addEventListener('change', onSettingsChange)", tab)

    def test_rows_are_the_shared_settings_row_with_a_tier_each(self):
        self.assertIn('function settingRow(o)', self.util)
        self.assertIn('function settingsTierBar(view, nAdv)', self.util)
        tab = self.js[self.js.index('function renderSettingsTab()'):self.js.index('function syncTierBar()')]
        self.assertNotIn('fieldRow(', tab)
        for call in re.findall(r'settingRow\(\{(.*?)\}\)', tab, re.S):
            self.assertRegex(call, r"tier: '(basic|advanced)'")

    def test_basic_and_advanced_words_are_the_standards(self):
        self.assertIn("'Basic settings'", self.util)
        self.assertIn("'Advanced settings'", self.util)
        self.assertIn('`The most common settings people change.', self.util)
        self.assertIn("'All related settings.'", self.util)

    def test_the_view_switch_and_the_tag_are_shared_parts(self):
        settings_page = _read('templates/settings.html')
        self.assertNotRegex(settings_page, r'(?m)^\.tierseg \{')
        self.assertRegex(self.css, r'(?m)^\.tierseg \{')
        badge = self.css[self.css.index('.tier-badge {'):]
        badge = badge[:badge.index('}')]
        self.assertIn('var(--purple-soft)', badge)
        self.assertIn('uppercase', badge)
        self.assertIn('.setlist[data-view="basic"] .frow[data-tier="advanced"]', self.css)

    def test_a_link_to_settings_opens_the_tab_on_its_block(self):
        for act in ("case 'settings': openSettings(", "case 'schedule': openSettings('check')"):
            self.assertIn(act, self.js)
        self.assertIn('if (settingsFocus) openSettings(settingsFocus);', self.js)

    def test_customize_is_per_device_and_in_place_here(self):
        init = self.js[self.js.index('const sectionLayout = initSectionLayout({'):]
        init = init[:init.index('});')]
        self.assertIn('perDevice: true', init)
        self.assertIn("barBefore: byId('gd-sections')", init)
        self.assertIn('{{ m.customize_btn(', self.tpl)
        self.assertIn('{{ customize_btn() }}', _read('templates/sports_game_check.html'))
        fn = self.util[self.util.index('function initSectionLayout('):self.util.index('// ── Delete-recording confirm body')]
        self.assertIn('`${saveUrl}_phone`', fn)
        self.assertIn('@media (min-width: 961px)', fn)
        self.assertIn('@media (max-width: 960px)', fn)
        for words in ('This arranges your desktop view. Your mobile view keeps its own layout.',
                      'This arranges your mobile view. Your desktop view keeps its own layout.',
                      'Reset to default', 'Done'):
            self.assertIn(words, fn)

    def test_the_other_pages_keep_their_one_layout_and_dialog(self):
        # A league's page moved onto the per-device layout with its rebuild (dev/changelog/1971),
        # an account's Overview with its own (dev/changelog/2075), a channel's with its own
        # (dev/changelog/2101).
        for page in ('static/js/rule-detail.js',):
            self.assertNotIn('perDevice', _read(page), page)

    def test_the_route_stamps_the_view_and_the_phone_layout(self):
        t = make_test_app()
        try:
            from app.database import UserPref
            acc = make_account()
            grp = make_group(name='Pref group', members=[make_channel(acc, name='One')])
            db.session.add(UserPref(key='group_detail_settings_view', value=json.dumps('advanced')))
            db.session.add(UserPref(key='group_detail_sections_both_phone',
                                    value=json.dumps({'order': ['channels', 'stats', 'check', 'format'], 'hidden': ['format']})))
            db.session.commit()
            body = t.client.get(f'/channel-groups/{grp.id}').get_data(as_text=True)
            self.assertIn('id="gd-settings" data-view="advanced"', body)
            self.assertIn('settingsView: "advanced"', body)
            self.assertIn('sectionPrefPhone: {"hidden": ["format"], "order": ["channels", "stats", "check", "format"]}', body)
        finally:
            t.cleanup()


class WhatsOnAndActivityTabTests(unittest.TestCase):
    """What's on and Activity in the redesign's look (design/standard.md 4.7 to 4.12, mockup
    88, dev/changelog/1970). What's on keeps the TV Guide's grid (driven in jsdom by
    tests/test_group_whats_on.py) inside the new card; Activity is rows in one card, its chips
    and pages keeping the tab."""

    def setUp(self):
        self.tpl = _read('templates/channels/group_detail.html')
        self.wo = _read('templates/channels/_group_whats_on.html')
        self.rows = _read('templates/channels/_activity_list.html')
        self.js = _read('static/js/guide-schedules.js')

    def _activity(self):
        panel = self.tpl.index('data-tab-panel="activity"')
        return self.tpl[panel:self.tpl.index('data-tab-panel="settings"', panel)]

    def test_whats_on_is_a_card_with_its_tile_its_note_and_a_foot(self):
        self.assertIn('<section class="card band-list" data-section="whatson" id="sched-card">', self.wo)
        self.assertIn("{{ icon_tile('airings', 'blue') }}What's on", self.wo)
        self.assertIn('<p class="card-note">Every schedule', self.wo)
        foot = self.wo[self.wo.index('class="card-foot sched-foot"'):]
        for part in ('id="sched-counts"', 'id="sched-legend"', 'id="sched-more"'):
            self.assertIn(part, foot, part)
        # The chips name themselves, so the clusters carry no labels on this card.
        self.assertNotIn('guide-cluster-label', self.wo)
        self.assertNotIn('sched-short', self.wo)
        self.assertNotIn('guide-statusbar', self.wo)

    def test_a_long_list_of_schedules_opens_past_its_first_twelve(self):
        self.assertIn('const SCHED_FIRST = 12;', self.js)
        self.assertIn('if (!SCHED.showAll) rows = rows.slice(0, SCHED_FIRST);', self.js)
        self.assertIn("e.target.closest('#sched-more')", self.js)

    def test_activity_is_rows_in_one_card(self):
        part = self._activity()
        self.assertIn('<section class="card band-list" id="gd-activity">', part)
        self.assertIn('<div class="toolbar list-bar">', part)
        self.assertIn("{% include 'channels/_activity_list.html' with context %}", part)
        self.assertNotIn("_timeline.html", part)
        self.assertIn('<div class="card-foot">', part)
        self.assertIn('Newer</a>', part)
        self.assertIn('Older {{ icon', part)
        self.assertIn('class="empty-state"', part)

    def test_the_timeline_reads_one_tone_table_and_one_breakdown(self):
        self.assertIn("{% from 'channels/_timeline_kinds.html' import ch_dot %}", self.rows)
        self.assertIn("{% include 'channels/_timeline_breakdown.html' %}", self.rows)
        self.assertNotIn('{% set ch_dot = {', self.rows)
        # The dot-and-line form went when the channel page's History moved onto these rows
        # (dev/changelog/2103): one renderer, so a new kind of entry is taught once.
        self.assertFalse(os.path.exists(os.path.join(REPO, 'templates', 'channels', '_timeline.html')))

    def test_a_row_is_its_chip_what_happened_and_when(self):
        self.assertIn('<li class="act-row">', self.rows)
        for part in ('class="act-lead"', 'class="row-main"', 'class="row-name"', 'class="row-sub"',
                     'class="act-when"'):
            self.assertIn(part, self.rows, part)
        # An event's label is its name and never cut inside a chip; the chip says its kind.
        self.assertIn("am.status_badge('b-warn', 'Problem')", self.rows)
        self.assertIn("am.status_badge('b-neutral', 'Change')", self.rows)
        self.assertIn('{{ entry.obj.event_type | event_label }}', self.rows)


class ActivityKeepsItsTabTests(unittest.TestCase):
    """dev/docs/BUGS.md 2026-12-10 11:16: the Activity tab's filter chips linked to the group page
    with no `tab=`, so a reload or a new tab after picking one opened the Channels tab, and
    after a plain click the address bar held that same tab-less link."""

    def setUp(self):
        from datetime import datetime, timedelta
        from tests.support.seed import make_recording
        from app.database import GROUP_GUIDE_ADDED
        self.t = make_test_app()
        acc = make_account()
        ch = make_channel(acc, name='Member')
        self.group = make_group(name='Busy group', members=[ch])
        make_recording(status='COMPLETED', group_id=self.group.id, channel_id=ch.id)
        db.session.add(ChannelGroupEvent(group_id=self.group.id, event_type=GROUP_GUIDE_ADDED,
                                         detail='added', timestamp=datetime.utcnow() - timedelta(minutes=5)))
        db.session.commit()

    def tearDown(self):
        self.t.cleanup()

    def test_every_chip_links_back_to_the_activity_tab(self):
        html = self.t.client.get(f'/channel-groups/{self.group.id}?tab=activity').get_data(as_text=True)
        card = html[html.index('id="gd-activity"'):html.index('data-tab-panel="settings"')]
        hrefs = re.findall(r'data-hist="\w+" href="([^"]+)"', card)
        self.assertGreaterEqual(len(hrefs), 3, card)
        for href in hrefs:
            self.assertIn('tab=activity', href, href)
        # And the rows are drawn: the recording carries its status chip, the event a Change.
        self.assertEqual(card.count('class="act-row"'), 2, card)
        self.assertIn('Added to the TV Guide', card)
        self.assertIn('>Change</span>', card)


if __name__ == '__main__':
    unittest.main()
