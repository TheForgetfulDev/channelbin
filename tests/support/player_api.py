"""The player API's test rig (app/player_api.py, app/routes/player_api.py): the output feed's
rig with the player API on, one paired TV, and a request helper that carries its token."""
import app.output_feed as feed
from app import player_api
from tests.support.output_feed import FeedCase, both_on

V1 = '/api/player/v1'


class PlayerCase(FeedCase):
    """A feed with the player API on and one TV, Living room, already paired."""
    FEED = both_on()

    def setUp(self):
        super().setUp()
        player_api.reset_for_tests()
        self.addCleanup(player_api.reset_for_tests)
        self.token, self.device_id = self.pair('Living room')

    def pair(self, name, login=None):
        """Pair a TV the way one pairs: a code, a person's yes, the TV's next poll."""
        made = player_api.start_pairing('192.168.1.60', '0.1.0')
        player_api.claim(made['code'], name, (login or self.login).id)
        status, found = player_api.poll_pairing(made['code'], made['poll'])
        self.assertEqual(status, player_api.PAIR_DONE)
        return found['token'], found['device']['id']

    def auth(self, token=None):
        return {'Authorization': f'Bearer {token or self.token}'}

    def api(self, path, token=None, **kwargs):
        return self.client.get(V1 + path, headers=self.auth(token), **kwargs)

    def send(self, path, body=None, token=None):
        return self.client.post(V1 + path, json=body or {}, headers=self.auth(token))

    def tv_play(self, play_id='play-1', device_id=None, feed_id=None):
        """A live play of this TV's, registered as start_session() leaves one."""
        s = self.session(feed_id or feed.feed_id_of(self.alpha))
        s.device_id, s.device_name, s.play_id = device_id or self.device_id, 'Living room', play_id
        s.feed_login_id, s.feed_login = self.login.id, self.login.username
        return s

    def _cfg(self):
        from app.config import load_config
        return load_config()
