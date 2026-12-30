"""The MCP server's tools for channel collections and the leave to use them
(app/mcp_collections.py, app/mcp_tools.py, app/routes/ai_mcp_page.py::changes(),
dev/docs/DESIGN-ai-mcp.md 3.4, dev/changelog/2472). No dev/docs/BUGS.md entry: a feature.

Every call goes through POST /api/mcp, as an AI app's does. Throwaway temp SQLite DB.
  python3 -m unittest tests.test_mcp_collections
"""
import unittest
from unittest import mock

from sqlalchemy.exc import OperationalError

from app import channel_collections as cc
from app import config as cfgmod
from app import database as dbm
from app import db, mcp_history, mcp_tools, output_arrangement
from app.database import (Channel, ChannelCollection, OnDemandTestJob, OutputCategoryChange, OutputDynamicCategory,
                          OutputDynamicMember, Tag, TagPattern)
from tests.support.seed import make_account, make_channel
from tests.test_mcp_server import _McpApp, _mcp_cfg

READS = ('channel_categories', 'preview_channel_search', 'channel_collections')
WRITES = ('create_channel_collection', 'change_channel_collection_search', 'rename_channel_collection',
          'add_to_channel_collection', 'leave_out_of_channel_collection', 'delete_channel_collection')

#: (name, category) on two accounts whose providers name the NBC category differently.
CHANNELS = {
    'Acme': (('US: NBC 4 NEW YORK (WNBC)', 'US| NBC'), ('US: NBC 10 NEWPORT NEWS (WAVY)', 'US| NBC'),
             ('US: NBC NEWS NOW', 'US| NBC'), ('US: TELEMUNDO 47 NBC (WNJU)', 'US| NBC'),
             ('US: CBS 2 NEW YORK', 'US| CBS')),
    'Bolt': (('NBC 5 CHICAGO', 'NBC Network'), ('NBC GOLF', 'NBC Network')),
}
NBC = {'query': 'nbc -telemundo -golf -"news now"', 'categories': ['US| NBC', 'NBC Network']}
LOCALS = ['NBC 5 CHICAGO', 'US: NBC 10 NEWPORT NEWS (WAVY)', 'US: NBC 4 NEW YORK (WNBC)']


class _Case(_McpApp):
    SCOPE = 'read_write'

    def setUp(self):
        super().setUp()
        self.t.sandbox_config(_mcp_cfg(api_key_scope=self.SCOPE))
        self.ids = {}
        for account, rows in CHANNELS.items():
            acc = make_account(name=account)
            for name, category in rows:
                self.ids[name] = make_channel(acc, name=name, category_name=category).id
        db.session.commit()
        output_arrangement.reconcile()

    def ok(self, name, /, **arguments):
        result = self.call(name, arguments)
        self.assertFalse(result.get('isError'), result)
        db.session.remove()
        return result['structuredContent']

    def refused(self, name, /, **arguments):
        result = self.call(name, arguments)
        self.assertTrue(result.get('isError'), result)
        db.session.remove()
        return result['content'][0]['text']

    def made(self, **arguments):
        return self.ok('create_channel_collection', **{'name': 'NBC', **NBC, **arguments})['collection_id']

    def held(self, coll_id):
        return sorted(c['name'] for c in self.ok('channel_collections', collection_id=coll_id)['channels'])

    def events(self, kind):
        db.session.remove()
        return dbm.McpEvent.query.filter_by(kind=kind).order_by(dbm.McpEvent.id).all()


class LeaveToChangeTests(_Case):
    """Who may call a write, decided by the server."""

    def listed(self):
        return {t['name']: t for t in self.rpc('tools/list').get_json()['result']['tools']}

    def test_with_changes_off_no_write_is_listed_or_runs(self):
        self.t.sandbox_config(_mcp_cfg(api_key_scope='read'))
        self.assertFalse(set(WRITES) & set(self.listed()))
        self.assertTrue(set(READS) <= set(self.listed()))
        self.assertIn('No tool named', self.refused('create_channel_collection', name='NBC', **NBC))
        self.assertEqual(ChannelCollection.query.count(), 0)

    def test_with_changes_on_every_write_is_listed_with_its_hints(self):
        listed = self.listed()
        self.assertEqual({t.name for t in mcp_tools.write_tools()}, set(WRITES))
        takes_away = {'change_channel_collection_search', 'leave_out_of_channel_collection',
                      'delete_channel_collection'}
        for name in WRITES:
            hints = listed[name]['annotations']
            self.assertIs(hints['readOnlyHint'], False, name)
            self.assertIs(hints['destructiveHint'], name in takes_away, name)
        self.assertIs(listed['alerts']['annotations']['readOnlyHint'], True)

    def test_one_change_switched_off_leaves_the_others(self):
        self.t.sandbox_config(_mcp_cfg(api_key_scope='read_write', tools_off=['delete_channel_collection', 'alerts']))
        self.assertNotIn('delete_channel_collection', self.listed())
        self.assertIn('alerts', self.listed())
        coll_id = self.made()
        self.refused('delete_channel_collection', collection_id=coll_id, confirm=True)
        self.assertEqual(ChannelCollection.query.count(), 1)

    def test_a_switched_off_list_that_cannot_be_read_stops_every_change(self):
        for bad in ('delete_channel_collection', 7, {'a': 1}):
            self.t.sandbox_config(_mcp_cfg(api_key_scope='read_write', tools_off=bad))
            self.assertFalse(set(WRITES) & set(self.listed()), bad)

    def test_the_connect_text_says_which_it_is(self):
        def text():
            return self.rpc('initialize', {'protocolVersion': '2025-11-25', 'capabilities': {},
                                           'clientInfo': {'name': 'x', 'version': '1'}}).get_json()['result']['instructions']
        self.assertIn('some of them change it', text())
        self.t.sandbox_config(_mcp_cfg(api_key_scope='read'))
        self.assertIn('cannot change anything', text())


class FindTests(_Case):
    def test_categories_across_accounts_with_their_counts(self):
        got = self.ok('channel_categories', contains='nbc')
        self.assertEqual(got['categories'], [{'name': 'NBC Network', 'channels': 2}, {'name': 'US| NBC', 'channels': 4}])
        self.assertEqual([c['name'] for c in self.ok('channel_categories', account='bolt')['categories']], ['NBC Network'])

    def test_a_preview_lists_what_is_found_and_what_the_words_removed(self):
        got = self.ok('preview_channel_search', **NBC)
        self.assertEqual(sorted(got['channels']), LOCALS)
        self.assertEqual(sorted(got['removed_by_the_words']['channels']),
                         ['NBC GOLF', 'US: NBC NEWS NOW', 'US: TELEMUNDO 47 NBC (WNJU)'])
        self.assertEqual(ChannelCollection.query.count(), 0)

    def test_a_loose_word_shows_the_good_channel_it_removed(self):
        got = self.ok('preview_channel_search', query='nbc -news', categories=NBC['categories'])
        self.assertIn('US: NBC 10 NEWPORT NEWS (WAVY)', got['removed_by_the_words']['channels'])

    def test_a_preview_counts_hidden_channels(self):
        db.session.get(Channel, self.ids['NBC 5 CHICAGO']).hidden = True
        db.session.commit()
        got = self.ok('preview_channel_search', **NBC)
        self.assertNotIn('NBC 5 CHICAGO', got['channels'])
        self.assertEqual(sum(got['not_offered'].values()), 1)

    def test_bad_searches_say_what_is_wrong(self):
        self.assertIn("'US | NBC'", self.refused('preview_channel_search', categories=['US | NBC']))
        self.assertIn('no account is named', self.refused('preview_channel_search', query='nbc', accounts=['Nope']))
        self.assertIn('all or any', self.refused('preview_channel_search', query='nbc', match='some'))

    def test_a_search_that_could_not_run_says_why(self):
        with mock.patch('app.routes.channel_search.whole_search', return_value=({'error': 'Too busy.'}, 503)):
            self.assertIn('Too busy.', self.refused('preview_channel_search', **NBC))


class CreateTests(_Case):
    def test_a_collection_a_search_keeps_filled(self):
        got = self.ok('create_channel_collection', name='NBC', **NBC)
        self.assertTrue(got['changed'])
        self.assertEqual(got['channels'], 3)
        self.assertEqual(self.held(got['collection_id']), LOCALS)
        self.assertEqual({k: got['search'][k] for k in NBC}, NBC)
        # The search is saved, not the channels it found: a new local joins at the next refresh.
        acc = db.session.get(Channel, self.ids['NBC 5 CHICAGO']).account
        make_channel(acc, name='NBC 7 BOSTON', category_name='NBC Network')
        make_channel(acc, name='NBC GOLF 2', category_name='NBC Network')
        db.session.commit()
        output_arrangement.reconcile()
        cc.refresh_now(cc.of_collection(got['collection_id']), 'test')
        self.assertEqual(self.held(got['collection_id']), sorted([*LOCALS, 'NBC 7 BOSTON']))

    def test_its_history_says_an_ai_app_made_it(self):
        coll_id = self.made()
        line = OutputCategoryChange.query.filter_by(collection_id=coll_id).one()
        self.assertIn('an AI app', line.trigger_label)

    def test_the_daily_check_can_be_left_off(self):
        for name, sent, daily in (('A', {}, True), ('B', {'daily_check': False}, False)):
            coll_id = self.made(name=name, **sent)
            self.assertIs(bool(OnDemandTestJob.query.filter_by(collection_id=coll_id).one().recurring), daily)

    def test_refusals_make_nothing(self):
        self.assertIn('give a search', self.refused('create_channel_collection', name='Empty'))
        self.refused('create_channel_collection', name='', **NBC)
        self.refused('create_channel_collection', name='Typo', categories=['nope'])
        self.assertEqual(ChannelCollection.query.count(), 0)
        self.made()
        self.refused('create_channel_collection', name='NBC', **NBC)
        self.assertEqual(ChannelCollection.query.count(), 1)


class ChangeTests(_Case):
    def test_only_what_is_sent_changes_and_the_old_search_comes_back(self):
        coll_id = self.made()
        got = self.ok('change_channel_collection_search', collection_id=coll_id, query='nbc -telemundo')
        self.assertEqual((got['joined'], got['left']), (2, 0))
        self.assertEqual(got['search']['categories'], NBC['categories'])
        self.assertEqual(got['search_before']['query'], NBC['query'])
        same = self.ok('change_channel_collection_search', collection_id=coll_id, query='nbc -telemundo')
        self.assertFalse(same['changed'])

    def test_a_filter_no_argument_can_set_stays(self):
        db.session.add(tag := Tag(name='keep'))
        db.session.flush()
        db.session.add(TagPattern(tag_id=tag.id, pattern='nbc'))
        db.session.commit()
        coll_id = cc.make_collection('Tagged', 'q=nbc&f.tag=keep')['id']
        self.ok('change_channel_collection_search', collection_id=coll_id, query='nbc -golf')
        self.assertIn('f.tag=keep', db.session.get(ChannelCollection, coll_id).search_params)

    def test_leave_out_put_back_and_add_by_hand(self):
        coll_id = self.made()
        chicago, cbs = self.ids['NBC 5 CHICAGO'], self.ids['US: CBS 2 NEW YORK']
        got = self.ok('leave_out_of_channel_collection', collection_id=coll_id, channel_ids=[chicago, cbs])
        self.assertEqual((got['moved'], got['not_in_it']), (1, [cbs]))
        self.assertNotIn('NBC 5 CHICAGO', self.held(coll_id))
        again = self.ok('leave_out_of_channel_collection', collection_id=coll_id, channel_ids=[chicago])
        self.assertFalse(again['changed'])
        self.ok('leave_out_of_channel_collection', collection_id=coll_id, channel_ids=[chicago], put_back=True)
        self.assertEqual(self.held(coll_id), LOCALS)
        self.assertEqual(self.ok('add_to_channel_collection', collection_id=coll_id, channel_ids=[cbs])['added'], 1)
        self.assertIn('US: CBS 2 NEW YORK', self.held(coll_id))

    def test_rename(self):
        coll_id = self.made()
        self.ok('rename_channel_collection', collection_id=coll_id, name='NBC locals')
        self.assertEqual(db.session.get(ChannelCollection, coll_id).name, 'NBC locals')

    def test_delete_needs_the_confirm(self):
        coll_id = self.made()
        asked = self.ok('delete_channel_collection', collection_id=coll_id)
        self.assertFalse(asked['changed'])
        self.assertEqual(ChannelCollection.query.count(), 1)
        self.assertTrue(self.ok('delete_channel_collection', collection_id=coll_id, confirm=True)['changed'])
        self.assertEqual((ChannelCollection.query.count(), OutputDynamicMember.query.count()), (0, 0))
        self.assertEqual(Channel.query.count(), 7)

    def test_one_that_does_not_exist(self):
        for name in WRITES[1:]:
            args = {'collection_id': 999, 'query': 'x', 'name': 'x', 'channel_ids': [1]}
            keys = mcp_tools.TOOLS[name].input_schema['properties']
            self.assertIn('no longer exists', self.refused(name, **{k: v for k, v in args.items() if k in keys}), name)


class CountTests(_Case):
    """What the AI app is told, against what the collection holds."""

    def test_channels_the_iptv_output_holds_back_still_joined(self):
        from app import dynamic_categories as dc
        coll_id = self.made()
        dc.put_on_output(coll_id)
        OutputDynamicCategory.query.filter_by(collection_id=coll_id).one().bar_min_score = 50
        db.session.commit()
        got = self.ok('change_channel_collection_search', collection_id=coll_id, query='nbc')
        self.assertEqual((got['channels'], got['joined'], got['left']), (6, 3, 0))

    def test_one_already_left_out_does_not_leave_again(self):
        coll_id = self.made()
        chicago = [self.ids['NBC 5 CHICAGO']]
        self.ok('leave_out_of_channel_collection', collection_id=coll_id, channel_ids=chicago)
        got = self.ok('change_channel_collection_search', collection_id=coll_id, query=NBC['query'] + ' -chicago')
        self.assertEqual((got['channels'], got['left']), (2, 0))
        back = self.ok('leave_out_of_channel_collection', collection_id=coll_id, channel_ids=chicago, put_back=True)
        self.assertIn('1 of them are still not in it', back['summary'])

    def test_a_refresh_that_fails_says_the_channels_are_not_worked_out(self):
        coll_id = self.made()
        with mock.patch.object(cc, '_refresh_one', side_effect=OperationalError('x', {}, Exception('locked'))):
            got = self.ok('change_channel_collection_search', collection_id=coll_id, query='nbc')
        self.assertIn('working out its channels failed', got['summary'])
        self.assertIn('problem', got)

    def test_a_preview_is_what_the_collection_would_hold(self):
        chicago = self.ids['NBC 5 CHICAGO']
        with mock.patch('app.accounts.channel_unlisted', side_effect=lambda row, _bounds: row.id == chicago):
            got = self.ok('preview_channel_search', **NBC)
            made = self.ok('create_channel_collection', name='NBC', **NBC)
        self.assertEqual((got['total'], made['channels']), (2, 2))
        self.assertEqual(got['not_offered'], {'no longer listed by the IPTV provider': 1})

    def test_channels_by_id(self):
        chicago = self.ids['NBC 5 CHICAGO']
        self.assertIn('999999', self.refused('create_channel_collection', name='X', channel_ids=[chicago, 999999]))
        self.assertEqual(ChannelCollection.query.count(), 0)
        got = self.ok('create_channel_collection', name='X', channel_ids=[chicago], query='', match='all', categories=[])
        self.assertEqual((got['channels'], got['joined'], got['search']), (1, 1, None))
        both = self.ok('create_channel_collection', name='Y', channel_ids=[self.ids['US: CBS 2 NEW YORK']], **NBC)
        self.assertEqual((both['channels'], both['joined']), (4, 4))
        self.assertIn('999999', self.refused('add_to_channel_collection', collection_id=got['collection_id'],
                                             channel_ids=[999999]))


class TellingTests(_Case):
    """What a change leaves behind: the History line, and the IPTV output's kept answers."""

    def test_a_change_is_a_history_line_naming_the_app_and_what_it_did(self):
        r = self.rpc('tools/call', {'name': 'create_channel_collection', 'arguments': {'name': 'NBC', **NBC}},
                     headers={'User-Agent': 'claude-code/2.1'})
        self.assertFalse(r.get_json()['result'].get('isError'))
        (row,) = self.events(dbm.MCP_CHANGED)
        self.assertEqual((row.tool, row.client), ('create_channel_collection', 'claude-code/2.1'))
        self.assertIn('Made the channel collection "NBC"', row.detail)
        line = mcp_history.describe(row)
        self.assertEqual(mcp_history.bucket_of(line), mcp_history.CHANGES)
        self.assertIn('claude-code/2.1', line['source'])

    def test_a_delete_that_only_asked_is_no_change(self):
        coll_id = self.made()
        self.ok('delete_channel_collection', collection_id=coll_id)
        self.assertEqual(len(self.events(dbm.MCP_CHANGED)), 1)
        self.assertIn('nothing was changed', mcp_history.describe(self.events(dbm.MCP_READ)[-1])['what'])

    def test_a_change_drops_the_iptv_outputs_kept_answers_and_a_read_does_not(self):
        from app import output_feed
        coll_id = self.made()
        with mock.patch.object(output_feed, 'forget_answers') as forget, \
                mock.patch('app.output_arrangement.reconcile_guarded') as reconcile:
            self.ok('channel_collections')
            self.ok('delete_channel_collection', collection_id=coll_id)
            self.assertEqual((forget.call_count, reconcile.call_count), (0, 0))
            self.ok('rename_channel_collection', collection_id=coll_id, name='Other')
            self.assertEqual((forget.call_count, reconcile.call_count), (1, 1))

    def test_a_write_that_breaks_says_it_may_have_been_made(self):
        coll_id = self.made()
        with mock.patch('app.channel_collections.rename_collection', side_effect=RuntimeError('boom')):
            told = self.refused('rename_channel_collection', collection_id=coll_id, name='Other')
        self.assertIn('may have made the change', told)


class PageSwitchTests(_McpApp):
    """The page's two switches (POST /api/ai-mcp/changes)."""

    def post(self, **body):
        from tests.support.csrf import csrf_token
        return self.client.post('/api/ai-mcp/changes', json=body, headers={'X-CSRFToken': csrf_token(self.client)})

    def mcp(self):
        return cfgmod.load_config()['integrations']['mcp']

    def kinds(self):
        db.session.remove()
        return [r.kind for r in dbm.McpEvent.query.order_by(dbm.McpEvent.id)]

    def test_on_and_off_are_saved_and_written_once_each(self):
        for on in (True, True, False):
            self.assertEqual(self.post(on=on).status_code, 200)
            self.assertEqual(self.mcp()['api_key_scope'], 'read_write' if on else 'read')
        self.assertEqual(self.kinds(), [dbm.MCP_CHANGES_ON, dbm.MCP_CHANGES_OFF])

    def test_one_change_off_and_on_again(self):
        name = 'delete_channel_collection'
        self.post(on=False, tool=name)
        self.assertEqual(self.mcp()['tools_off'], [name])
        self.post(on=False, tool=name)
        self.post(on=True, tool=name)
        self.assertEqual(self.mcp()['tools_off'], [])
        self.assertEqual(self.kinds(), [dbm.MCP_TOOL_OFF, dbm.MCP_TOOL_ON])

    def test_what_it_refuses(self):
        self.assertEqual(self.post(on='yes').status_code, 400)
        self.assertEqual(self.post(on=False, tool='alerts').status_code, 404)
        self.assertEqual(self.post(on=False, tool=['x']).status_code, 404)

    def test_deleting_the_key_takes_the_leave_back(self):
        from tests.support.csrf import csrf_token
        self.post(on=True)
        self.client.delete('/api/ai-mcp/key', headers={'X-CSRFToken': csrf_token(self.client)})
        self.assertEqual(self.mcp()['api_key_scope'], 'read')
        self.assertIn(dbm.MCP_CHANGES_OFF, self.kinds())

    def test_the_page_shows_which_are_allowed(self):
        body = self.client.get('/ai-mcp?tab=settings').get_data(as_text=True)
        self.assertIn('data-act="changes" data-to="on"', body)
        self.assertEqual(body.count('data-act="change" '), len(WRITES))
        self.assertIn('AI apps may only read until', body)
        self.t.sandbox_config(_mcp_cfg(api_key_scope='read_write', tools_off=['delete_channel_collection']))
        body = self.client.get('/ai-mcp?tab=settings').get_data(as_text=True)
        self.assertIn('data-tool="delete_channel_collection" data-to="on"', body)
        self.assertIn('data-tool="rename_channel_collection" data-to="off"', body)
        self.assertEqual(body.count('>Allowed<'), len(WRITES) - 1)


if __name__ == '__main__':
    unittest.main()
