"""A local stand-in for ESPN's scoreboard API, over real HTTP.

The shapes are ESPN's own as measured for dev/docs/DESIGN-sports-data.md 19.1 on 2026-12-17: one
answer per `dates=YYYYMMDD` (an Eastern day) or `dates=YYYY` (a racing season), every game with a
`score` ("0" before it starts), a finished game's `detail` saying `Final/OT`, `notes`, odds and
leaders riding along, the networks in `geoBroadcasts`, racing sessions as competitions typed
`FP1`/`Qual`/`Race`, and NASCAR's one race with no type at all. The data is made up.

Faults (`fault`), the ways the design says ESPN can fail (19.8): 'forbidden' (HTTP 403, as its edge
answered some user agents from data-center addresses, Teamarr's #615), 'rate_limited' (HTTP 429,
with `retry_after` as its header when set), 'server' (HTTP 500), 'not_json' (HTTP 200 with an HTML
body), 'no_events' (JSON with no events list), 'no_ids' (every game without its `id`), 'no_networks'
(every game without `geoBroadcasts`).
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SCORE_WORDS = ('27', 'Final/OT', 'Game 4, series tied 2-2', '-6.5', 'Leading scorer')


def _status(name, state, completed):
    return {'clock': 1712.0, 'displayClock': '4:32', 'period': 3,
            'type': {'id': '1', 'name': name, 'state': state, 'completed': completed,
                     'description': name.title(), 'detail': 'Final/OT', 'shortDetail': 'Final/OT'}}


def network(name, kind='TV', market='National'):
    return {'type': {'id': '1', 'shortName': kind}, 'market': {'id': '1', 'type': market},
            'media': {'shortName': name, 'logo': 'https://example.test/logo.png'}, 'lang': 'en', 'region': 'us'}


def team(team_id, display, short=None, location=None, name=None, abbreviation=None):
    location = location if location is not None else display.rsplit(' ', 1)[0]
    name = name if name is not None else display.rsplit(' ', 1)[-1]
    return {'id': str(team_id), 'displayName': display, 'shortDisplayName': short or name,
            'abbreviation': abbreviation or display[:3].upper(), 'location': location, 'name': name,
            'logo': 'https://example.test/team.png'}


def matchup(event_id, home, away, when, *, status=('STATUS_SCHEDULED', 'pre', False), networks=None,
            season_type=2, venue='Pretend Arena', city='Pretendville', competitors=None):
    """One game, `home` and `away` from team(). `when` is UTC, ESPN's spelling ('2099-03-02T00:00Z')."""
    comps = competitors if competitors is not None else [
        {'id': home['id'], 'homeAway': 'home', 'team': home, 'score': '27',
         'linescores': [{'value': 14}], 'records': [{'summary': '10-2'}], 'leaders': [{'name': 'Leading scorer'}]},
        {'id': away['id'], 'homeAway': 'away', 'team': away, 'score': '24'},
    ]
    comp = {'id': str(event_id), 'date': when, 'timeValid': True, 'competitors': comps,
            'venue': {'fullName': venue, 'address': {'city': city, 'state': 'PR'}},
            'status': _status(*status), 'notes': [{'headline': 'Game 4, series tied 2-2'}],
            'odds': [{'details': '-6.5'}],
            'broadcasts': [{'market': 'national', 'names': [n['media']['shortName'] for n in (networks or [])]}],
            'geoBroadcasts': networks or []}
    return {'id': str(event_id), 'uid': f's:1~e:{event_id}', 'date': when,
            'name': f"{away.get('displayName', away['id'])} at {home.get('displayName', home['id'])}", 'shortName': 'X @ Y',
            'season': {'year': 2099, 'type': season_type, 'slug': 'regular-season'},
            'competitions': [comp], 'status': _status(*status)}


def race_weekend(event_id, name, sessions, *, circuit='Pretend Circuit'):
    """A racing event: `sessions` is [(abbreviation or None, when, status)], each its own competition."""
    comps = []
    for i, (abbreviation, when, status) in enumerate(sessions):
        comp = {'id': f'{event_id}{i}', 'date': when, 'status': _status(*status), 'timeValid': True,
                'competitors': [{'id': '1', 'athlete': {'displayName': 'Pretend Driver'}, 'order': 1}],
                'geoBroadcasts': [network('Pretend TV')]}
        if abbreviation is not None:
            comp['type'] = {'id': str(i + 1), 'abbreviation': abbreviation}
        comps.append(comp)
    return {'id': str(event_id), 'date': sessions[0][1], 'name': name, 'shortName': name,
            'season': {'year': 2099, 'type': 2, 'slug': 'regular-season'},
            'circuit': {'fullName': circuit, 'address': {'city': 'Pretendville'}},
            'competitions': comps, 'status': _status(*sessions[0][2])}


class FakeEspn:
    """Holds what each league path answers for each `dates` key, and records every call as
    (path, query, user agent)."""

    def __init__(self):
        self.answers = {}   # (path, dates key) -> [events]
        self.calls = []
        self.fault = None
        self.retry_after = None
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body, ctype='application/json', headers=None):
                data = body.encode() if isinstance(body, str) else body
                self.send_response(status)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Length', str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                url = urlparse(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                path = url.path.split('/sports/', 1)[-1].rsplit('/scoreboard', 1)[0]
                fake.calls.append((path, query, self.headers.get('User-Agent')))
                if fake.fault == 'forbidden':
                    return self._send(403, '<html>Forbidden</html>', 'text/html')
                if fake.fault == 'rate_limited':
                    return self._send(429, '{"error":"too many"}',
                                      headers={'Retry-After': fake.retry_after} if fake.retry_after else None)
                if fake.fault == 'server':
                    return self._send(500, '<html>Error</html>', 'text/html')
                if fake.fault == 'not_json':
                    return self._send(200, '<html>Hello</html>', 'text/html')
                if fake.fault == 'no_events':
                    return self._send(200, json.dumps({'leagues': [], 'day': {'date': query.get('dates')}}))
                events = json.loads(json.dumps(fake.answers.get((path, query.get('dates')), [])))
                for e in events:
                    if fake.fault == 'no_ids':
                        e.pop('id', None)
                    if fake.fault == 'no_networks':
                        for c in e.get('competitions') or []:
                            c.pop('geoBroadcasts', None)
                return self._send(200, json.dumps({'leagues': [{'id': '1'}], 'events': events}))

        self._server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f'http://127.0.0.1:{self._server.server_address[1]}/apis/site/v2/sports'

    def stop(self):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
