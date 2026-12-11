from datetime import datetime, timezone, timedelta
import json
import ssl
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo
from unittest.mock import patch
import unittest
from sqlalchemy import insert, select
import test_app
from football import LEAGUES, parse_event, parse_standings, refresh, team_summary, view, poll_league, daily_boundary, request_refresh, failure_reason
from storage import football_cache, football_refresh


def event(id='1', day='2026-12-11T20:00Z', state='pre', home='1895', away='432', hs='0', aws='0', winner=None, name=None):
    return dict(id=id, date=day, competitions=[dict(timeValid=True,
        status={'type': dict(state=state, completed=state == 'post', shortDetail='FT' if state == 'post' else 'Scheduled', name=name or ('STATUS_FINAL' if state == 'post' else 'STATUS_SCHEDULED'))},
        competitors=[dict(homeAway='home', team=dict(id=home, displayName='Besiktas' if home == '1895' else 'Opponent'), score=hs, winner=winner == home),
                     dict(homeAway='away', team=dict(id=away, displayName='Besiktas' if away == '1895' else 'Opponent'), score=aws, winner=winner == away)])])


def dataset(events):
    return dict(teams=[dict(id='1895', name='Beşiktaş', short='BES', logo='https://a.espncdn.com/i/teamlogos/soccer/500/1895.png')],
                events=[parse_event(e, 'tur.1') for e in events], standings=[])


class FootballTests(unittest.TestCase):
    setUpClass = classmethod(test_app.FamilyTests.setUpClass.__func__)
    get = test_app.FamilyTests.get
    post = test_app.FamilyTests.post
    csrf = test_app.FamilyTests.csrf
    login = test_app.FamilyTests.login

    def setUp(self):
        test_app.FamilyTests.setUp(self)
        self.engine = self.app.extensions['database']
        self.now = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)

    def seed(self, events, league='tur.1'):
        data = dataset(events)
        for match in data['events']:
            match['league'] = league
        with self.engine.begin() as db:
            db.execute(insert(football_cache).values(league=league, payload=json.dumps(data), checked_at=self.now.isoformat()))

    def test_pages_require_login_and_default_team(self):
        for path in ['/football', '/football/today', '/football/games', '/football/table']:
            self.assertEqual(self.get(path).status_code, 302)
        self.login()
        self.assertTrue(self.get('/football').location.endswith('/football/today'))
        for tab in ('today', 'games', 'table'):
            self.assertEqual(self.get('/football/' + tab).status_code, 200)
        self.assertIn('Beşiktaş', self.get('/football/games').text)
        self.assertIn('Waiting for the first successful ESPN refresh.', self.get('/football/games').text)
        for path in ['/football/nope', '/football/games?team=bad', '/football/table?league=bad', '/football/games?day=oops']:
            self.assertIn(self.get(path).status_code, (400, 404))

    def test_local_date_filter_and_fixture_scores(self):
        self.seed([event(day='2026-12-11T23:30Z', state='post', hs='2', aws='1'), event(id='2', day='2026-12-11T20:00Z')])
        self.login()
        html = self.get('/football/games?league=tur.1&day=2026-12-12').text
        self.assertIn('00:30', html)
        self.assertIn('fixture-score">2', html)
        self.assertNotIn('21:00', html)
        self.assertIn('No matches scheduled', self.get('/football/games?league=eng.1&day=2026-12-12').text)

    def test_team_form_is_perspective_aware_and_limited(self):
        self.seed([event(id=str(i), day=f'2026-12-0{i+1}T20:00Z', state='post',
                         home='432', away='1895', hs='1', aws='2', winner='1895') for i in range(6)] +
                  [event(id=str(20+i), day=f'2026-12-{12+i}T20:00Z') for i in range(4)] +
                  [event(id='30', day='2026-12-11T20:00Z', name='STATUS_POSTPONED')])
        with self.engine.connect() as db:
            data = view(db, ZoneInfo('Europe/Berlin'), self.now)
        summary = team_summary(data['matches'], '1895', self.now)
        self.assertEqual(len(summary['recent']), 5)
        self.assertEqual([m['result'] for m in summary['recent']], ['W'] * 5)
        self.assertEqual(len(summary['upcoming']), 3)
        self.assertEqual(summary['last']['away_score'], '2')
        self.assertNotIn('30', [m['id'] for m in summary['upcoming']])

    def test_draw_and_shootout_winner(self):
        self.seed([event(state='post', hs='1', aws='1'), event(id='2', state='post', hs='1', aws='1', winner='432')])
        with self.engine.connect() as db:
            data = view(db, ZoneInfo('Europe/Berlin'), self.now)
        self.assertEqual([m['result'] for m in team_summary(data['matches'], '1895', self.now)['recent']], ['D', 'L'])

    def test_standings_nested_groups_and_stats(self):
        payload = dict(children=[dict(name='League phase', children=[dict(name='Group A', standings=dict(entries=[dict(team=dict(id='1895', displayName='Beşiktaş'), stats=[dict(name='points', displayValue='18'), dict(name='wins', displayValue='6')])]))])])
        groups = parse_standings(payload)
        self.assertEqual(groups[0]['name'], 'Group A')
        self.assertEqual(groups[0]['entries'][0]['points'], '18')
        self.assertEqual(groups[0]['entries'][0]['played'], '—')
        self.seed([])
        with self.engine.begin() as db:
            from sqlalchemy import update
            db.execute(update(football_cache).values(payload=json.dumps(dict(dataset([]), standings=groups))))
        self.login()
        self.assertIn('Group A', self.get('/football/table').text)
        self.assertIn('18</strong>', self.get('/football/table').text)

    def test_refresh_failure_retains_previous_snapshot(self):
        self.seed([event()])
        def failed(*args, **kwargs):
            raise ValueError('Provider offline')
        self.assertEqual(refresh(self.engine, self.now, failed), 6)
        with self.engine.connect() as db:
            row = db.execute(select(football_cache).where(football_cache.c.league == 'tur.1')).mappings().one()
        self.assertEqual(len(json.loads(row['payload'])['events']), 1)
        self.assertIn('failed', row['error'])

    def test_refresh_success_deduplicates_and_never_fetches_on_page_load(self):
        def feed(path, **params):
            if path.endswith('/teams'):
                return {'sports': [{'leagues': [{'teams': [{'team': dict(id='1895', displayName='Beşiktaş')}]}]}]}
            if path.endswith('/scoreboard'):
                return {'events': [event()]}
            return {'children': []}
        self.assertEqual(refresh(self.engine, self.now, feed), 0)
        with self.engine.connect() as db:
            rows = db.execute(select(football_cache)).mappings().all()
        self.assertEqual(len(rows), len(LEAGUES))
        self.assertTrue(all(len(json.loads(row['payload'])['events']) == 1 for row in rows))
        self.login()
        with patch('football.urlopen', side_effect=AssertionError('No web-request HTTP')):
            self.assertEqual(self.get('/football/games').status_code, 200)

    def test_upstream_names_are_escaped(self):
        data = event()
        data['competitions'][0]['competitors'][0]['team']['displayName'] = '<script>alert(1)</script>'
        self.seed([data])
        self.login()
        html = self.get('/football/games?league=tur.1&day=2026-12-11').text
        self.assertIn('&lt;script&gt;', html)
        self.assertNotIn('<script>', html)

    def test_device_timezone_changes_kickoff_and_match_day(self):
        self.seed([event(day='2026-12-11T23:30Z')])
        self.login()
        berlin = self.get('/football/games?league=tur.1&day=2026-12-12&tz=Europe/Berlin').text
        ny = self.get('/football/games?league=tur.1&day=2026-12-11&tz=America/New_York').text
        self.assertIn('00:30', berlin)
        self.assertIn('18:30', ny)
        self.assertIn('America/New_York', ny)
        self.assertIn('name="tz" value="America/New_York"', ny)
        self.assertIn('tz=America/New_York', ny)
        self.assertNotIn('class="fixture"', self.get('/football/games?league=tur.1&day=2026-12-12&tz=America/New_York').text)
        self.client.set_cookie('family-timezone', 'America%2FNew_York')
        self.assertIn('18:30', self.get('/football/games?league=tur.1&day=2026-12-11').text)
        self.assertEqual(self.get('/football/games?tz=bad/zone').status_code, 400)
        self.assertIn("script-src 'self'", self.get('/football/today').headers['Content-Security-Policy'])
        self.assertIn("script-src 'none'", self.get('/savings').headers['Content-Security-Policy'])

    def fresh(self, matches=()):
        data = dataset(matches)
        data.update(teams_checked_at=self.now.isoformat(),
                    fixtures_checked_at=daily_boundary(self.now).isoformat(),
                    standings_checked_at=self.now.isoformat(), history_year=self.now.year)
        return data

    def test_no_due_work_makes_zero_requests(self):
        fetch = unittest.mock.Mock(side_effect=AssertionError('Unexpected HTTP'))
        _, attempted, failed = poll_league('tur.1', self.fresh([event()]), self.now, fetch)
        self.assertFalse(attempted)
        self.assertFalse(failed)
        fetch.assert_not_called()

    def test_daily_baseline_only_runs_once_and_teams_are_weekly(self):
        calls = []
        def fetch(path, **params):
            calls.append((path, params))
            return {'events': []} if path.endswith('/scoreboard') else {'children': []}
        now = self.now + timedelta(days=1)
        data, attempted, failed = poll_league('tur.1', self.fresh(), now, fetch)
        self.assertTrue(attempted)
        self.assertFalse(failed)
        self.assertEqual(len(calls), 3)  # Two fixture years and one table; no teams/history.
        self.assertFalse(any(path.endswith('/teams') for path, _ in calls))
        calls.clear()
        poll_league('tur.1', data, now + timedelta(minutes=30), fetch)
        self.assertEqual(calls, [])
        data['teams_checked_at'] = (now - timedelta(days=7)).isoformat()
        def teams(path, **params):
            calls.append(path)
            return {'sports': [{'leagues': [{'teams': []}]}]}
        poll_league('tur.1', data, now + timedelta(minutes=30), teams)
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0].endswith('/teams'))

    def test_postmatch_requests_are_grouped_and_stop_at_final(self):
        events = [event(id=str(i), day='2026-12-11T09:30Z') for i in range(2)]
        calls = []
        def fetch(path, **params):
            calls.append((path, params))
            return {'events': [event(id=str(i), day='2026-12-11T09:30Z', state='post', hs='3') for i in range(2)]} if path.endswith('/scoreboard') else {'children': []}
        data, _, failed = poll_league('tur.1', self.fresh(events), self.now, fetch)
        self.assertFalse(failed)
        self.assertEqual(len(calls), 2)  # One day scoreboard for both games, then table.
        self.assertTrue(all(m['completed'] for m in data['events']))
        calls.clear()
        poll_league('tur.1', data, self.now + timedelta(minutes=30), fetch)
        self.assertEqual(calls, [])

    def test_failed_result_checks_are_bounded_and_preserve_scores(self):
        data = self.fresh([event(day='2026-12-11T09:30Z')])
        fetch = unittest.mock.Mock(side_effect=ValueError('offline'))
        for i in range(8):
            data, _, _ = poll_league('tur.1', data, self.now + timedelta(minutes=30*i), fetch)
        self.assertEqual(fetch.call_count, 4)
        self.assertEqual(data['result_checks']['1']['count'], 4)
        self.assertFalse(data['events'][0]['completed'])

    def test_no_poll_before_expected_finish_or_for_postponed_games(self):
        fetch = unittest.mock.Mock(side_effect=AssertionError('Unexpected HTTP'))
        data = self.fresh([event(day='2026-12-11T10:00Z'), event(id='2', day='2026-12-11T09:30Z', name='STATUS_POSTPONED')])
        poll_league('tur.1', data, self.now, fetch)
        fetch.assert_not_called()

    def test_daily_boundary_tracks_berlin_dst(self):
        before = datetime(2026, 3, 29, 3, 30, tzinfo=timezone.utc)  # 05:30 local.
        after = datetime(2026, 3, 29, 4, 0, tzinfo=timezone.utc)  # 06:00 local.
        self.assertEqual(daily_boundary(before).date().isoformat(), '2026-03-28')
        self.assertEqual(daily_boundary(after).astimezone(timezone.utc), after)

    def test_daily_failures_back_off_and_keep_successful_parts(self):
        fetch = unittest.mock.Mock(side_effect=ValueError('offline'))
        data = self.fresh()
        data['fixtures_checked_at'] = (self.now - timedelta(days=1)).isoformat()
        for i in range(8):
            data, _, _ = poll_league('tur.1', data, self.now + timedelta(minutes=30*i), fetch)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(data['teams_checked_at'], self.now.isoformat())
        self.assertEqual(data['fixtures_checked_at'], (self.now - timedelta(days=1)).isoformat())

    def test_manual_refresh_is_authenticated_csrf_protected_and_queued_without_http(self):
        self.assertEqual(self.post('/football/refresh', {}).status_code, 400)
        self.login()
        with patch('football.urlopen', side_effect=AssertionError('No web HTTP')):
            response = self.post('/football/refresh', dict(csrf_token=self.csrf('/football/games'),
                page='games', team='1895', tz='America/New_York'))
        self.assertEqual(response.status_code, 303)
        self.assertIn('team=1895', response.location)
        self.assertIn('tz=America/New_York', response.location)
        with self.engine.connect() as db:
            queued = db.execute(select(football_refresh)).mappings().one()
        self.assertEqual(queued['state'], 'queued')
        self.assertIn('Refresh queued', self.get('/football/games').text)
        with self.engine.begin() as db:
            message = request_refresh(db, 'selisko', datetime.now(timezone.utc))
        self.assertIn('already', message)

    def test_manual_refresh_forces_current_fixtures_and_tables_and_completes(self):
        data = self.fresh()
        with self.engine.begin() as db:
            for league in LEAGUES:
                db.execute(insert(football_cache).values(league=league, payload=json.dumps(data), checked_at=self.now.isoformat()))
        with self.engine.begin() as db:
            request_refresh(db, 'mmtktl', self.now)
        calls = []
        def fetch(path, **params):
            calls.append(path)
            return {'events': []} if path.endswith('/scoreboard') else {'children': []}
        self.assertEqual(refresh(self.engine, self.now, fetch), 0)
        self.assertEqual(len(calls), 18)  # 2 fixture-year requests + table, for six leagues.
        self.assertFalse(any(path.endswith('/teams') for path in calls))
        with self.engine.connect() as db:
            self.assertEqual(db.execute(select(football_refresh.c.state)).scalar_one(), 'complete')
        with self.engine.begin() as db:
            self.assertIn('five minutes', request_refresh(db, 'selisko', self.now + timedelta(minutes=4)))
        with self.engine.begin() as db:
            self.assertIn('queued', request_refresh(db, 'selisko', self.now + timedelta(minutes=5)))

    def test_manual_refresh_failure_preserves_cache_and_reports_failure(self):
        self.seed([event()])
        with self.engine.begin() as db:
            request_refresh(db, 'mmtktl', self.now)
        self.assertEqual(refresh(self.engine, self.now, unittest.mock.Mock(side_effect=ValueError('offline'))), 6)
        with self.engine.connect() as db:
            self.assertEqual(db.execute(select(football_refresh.c.state)).scalar_one(), 'failed')
            row = db.execute(select(football_cache).where(football_cache.c.league == 'tur.1')).mappings().one()
        self.assertEqual(len(json.loads(row['payload'])['events']), 1)

    def test_initial_provider_failure_is_not_displayed_as_waiting(self):
        error = HTTPError('https://example.invalid/sensitive', 403, 'private response detail', {}, None)
        self.assertEqual(refresh(self.engine, self.now, unittest.mock.Mock(side_effect=error)), 6)
        self.login()
        page = self.get('/football/games').text
        self.assertIn('ESPN returned HTTP 403', page)
        self.assertIn('No fixture data has been collected yet', page)
        self.assertNotIn('Waiting for the first successful ESPN refresh', page)
        self.assertNotIn('sensitive', page)
        self.assertNotIn('private response detail', page)

    def test_failure_diagnostics_identify_tls_network_and_timeout_safely(self):
        self.assertIn('TLS', failure_reason(URLError(ssl.SSLCertVerificationError('private detail'))))
        self.assertIn('timed out', failure_reason(TimeoutError('private detail')))
        self.assertIn('DNS', failure_reason(URLError('private detail')))
        self.assertIn('format', failure_reason(KeyError('private detail')))

    def test_overdue_queue_is_identified_without_claiming_provider_failure(self):
        with self.engine.begin() as db:
            request_refresh(db, 'mmtktl', self.now)
        with self.engine.connect() as db:
            status = view(db, ZoneInfo('Europe/Berlin'), self.now + timedelta(minutes=8))['manual_status']
        self.assertTrue(status['delayed'])
        self.assertFalse(status['stalled'])
        self.login()
        with patch('football.datetime', wraps=datetime) as clock:
            clock.now.return_value = self.now + timedelta(minutes=8)
            self.assertIn('has not been picked up by the worker', self.get('/football/games').text)
