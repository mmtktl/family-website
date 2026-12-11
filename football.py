"""Cached ESPN football feeds. HTTP is confined to the scheduled refresh command."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import json
import logging
import ssl
from urllib.error import HTTPError, URLError
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from sqlalchemy import select, insert, update, text
from storage import football_cache, football_refresh, lock_account, USERS

LEAGUES = {
    'tur.1': 'Turkish Süper Lig', 'eng.1': 'Premier League',
    'esp.1': 'La Liga', 'ger.1': 'Bundesliga',
    'uefa.champions': 'UEFA Champions League', 'uefa.europa': 'UEFA Europa League',
}
DEFAULT_TEAM = '1895'


def espn(path, **params):
    url = 'https://site.api.espn.com/apis/' + path + '?' + urlencode(params)
    req = Request(url, headers={'User-Agent': 'FamilyFootball/1.0', 'Accept': 'application/json', 'Accept-Encoding': 'identity'})
    with urlopen(req, timeout=20) as response:
        data = response.read(12_000_001)
    if len(data) > 12_000_000:
        raise ValueError('ESPN response too large')
    return json.loads(data)


def parse_team(team):
    return dict(id=str(team['id']), name=team.get('displayName') or team.get('name') or 'Unknown team',
                short=team.get('abbreviation') or team.get('shortDisplayName') or '',
                # Construct image URL ourselves; never render arbitrary upstream URLs.
                logo=f"https://a.espncdn.com/i/teamlogos/soccer/500/{int(team['id'])}.png")


def score(value):
    if isinstance(value, dict):
        value = value.get('displayValue', value.get('value'))
    return str(value) if value is not None else None


def parse_event(event, league):
    c = event['competitions'][0]
    competitors = {p['homeAway']: p for p in c['competitors']}
    home, away = competitors['home'], competitors['away']
    status = c.get('status') or event.get('status') or {}
    kind = status.get('type', {})
    # Missing status must not silently turn a past game into an upcoming fixture.
    state = kind.get('state', 'unknown')
    return dict(id=str(event['id']), league=league, date=event['date'],
                home=parse_team(home['team']), away=parse_team(away['team']),
                home_score=score(home.get('score')), away_score=score(away.get('score')),
                home_winner=home.get('winner', False), away_winner=away.get('winner', False),
                completed=bool(kind.get('completed')), state=state,
                status=kind.get('shortDetail') or kind.get('description') or 'Status unavailable',
                status_name=kind.get('name', ''),
                time_valid=c.get('timeValid', event.get('timeValid', True)),
                venue=c.get('venue', {}).get('fullName', ''))


def parse_standings(payload):
    groups = []
    def walk(node):
        standings = node.get('standings', {})
        if 'entries' in standings:
            entries = []
            for i, entry in enumerate(standings['entries'], 1):
                stats = {s['name']: s.get('displayValue', str(s.get('value', '—'))) for s in entry.get('stats', [])}
                entries.append(dict(team=parse_team(entry['team']), rank=stats.get('rank', str(i)),
                    played=stats.get('gamesPlayed', '—'), won=stats.get('wins', '—'),
                    drawn=stats.get('ties', '—'), lost=stats.get('losses', '—'),
                    gf=stats.get('pointsFor', '—'), ga=stats.get('pointsAgainst', '—'),
                    gd=stats.get('pointDifferential', '—'), points=stats.get('points', '—'),
                    note=entry.get('note', {}).get('description', '')))
            groups.append(dict(name=node.get('name') or standings.get('displayName', 'Table'),
                               season=standings.get('seasonDisplayName', ''), entries=entries))
        for child in node.get('children', []):
            walk(child)
    walk(payload)
    return groups


SCHEDULE_ZONE = ZoneInfo('Europe/Berlin')
TERMINAL = {'STATUS_POSTPONED', 'STATUS_CANCELED', 'STATUS_CANCELLED', 'STATUS_ABANDONED'}
MAX_RESULT_CHECKS = 4
logger = logging.getLogger(__name__)


def failure_reason(error):
    """Useful diagnostics without logging response bodies, URLs or credentials."""
    if isinstance(error, HTTPError):
        return f'ESPN returned HTTP {error.code}'
    if isinstance(error, ssl.SSLError) or (isinstance(error, URLError) and isinstance(error.reason, ssl.SSLError)):
        return 'ESPN TLS certificate verification failed'
    if isinstance(error, (TimeoutError,)) or (isinstance(error, URLError) and isinstance(error.reason, TimeoutError)):
        return 'ESPN request timed out'
    if isinstance(error, (URLError, OSError)):
        return 'Could not connect to ESPN (check DNS and worker network access)'
    return 'Unexpected ESPN response format'


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')) if value else None


def daily_boundary(now):
    local = now.astimezone(SCHEDULE_ZONE)
    boundary = local.replace(hour=6, minute=0, second=0, microsecond=0)
    return boundary if local >= boundary else boundary - timedelta(days=1)


def collect_events(payload, league):
    if 'events' not in payload or len(payload['events']) >= 1000:
        raise ValueError('Missing or truncated ESPN fixtures')
    return [parse_event(event, league) for event in payload['events']]


def poll_league(league, old, now, fetch, force=False):
    """One scheduler tick; no HTTP unless a component or final result is due."""
    data = dict(old)
    events = {m['id']: m for m in old.get('events', [])}
    retry = dict(old.get('refresh_attempts', {}))
    if force:
        # Manual requests bypass daily fixture/table due times and their backoff;
        # the shared request cooldown still limits manual upstream traffic.
        for key in ('fixtures', 'standings'):
            retry.pop(key, None)
    checks = dict(old.get('result_checks', {}))
    errors = []
    reasons = dict(old.get('error_reasons', {}))
    attempted = False
    boundary = daily_boundary(now)
    day = now.astimezone(SCHEDULE_ZONE).date().isoformat()
    base = f'site/v2/sports/soccer/{league}'

    def component(key, due, work):
        nonlocal attempted
        attempt = retry.get(key, {})
        if not due or (attempt.get('day') == day and
            (attempt.get('count', 0) >= 3 or now - instant(attempt['at']) < timedelta(hours=1))):
            return
        attempted = True
        retry[key] = dict(day=day, at=now.isoformat(), count=attempt.get('count', 0)+1 if attempt.get('day') == day else 1)
        try:
            work()
            data[key + '_checked_at'] = now.isoformat()
            retry.pop(key, None)
            reasons.pop(key, None)
        except Exception as error:
            errors.append(key)
            reasons[key] = failure_reason(error)
            logger.warning('Football %s %s refresh failed: %s', league, key, reasons[key])

    def teams():
        payload = fetch(base + '/teams', limit=100)
        data['teams'] = [parse_team(t['team']) for t in payload['sports'][0]['leagues'][0]['teams']]

    def fixtures():
        # History is bootstrapped once per year; daily polling only updates current
        # and next year. Keep known results when ESPN omits an event.
        years = [now.year, now.year + 1]
        if data.get('history_year') != now.year:
            years.insert(0, now.year - 1)
        incoming = []
        for year in years:
            incoming.extend(collect_events(fetch(base + '/scoreboard', dates=year, limit=1000), league))
        events.update({m['id']: m for m in incoming})
        if any(m['completed'] and not next((e.get('completed') for e in old.get('events', []) if e['id'] == m['id']), False) for m in incoming):
            data['standings_pending'] = True
        data['history_year'] = now.year

    def standings():
        payload = fetch(f'v2/sports/soccer/{league}/standings')
        if not any(k in payload for k in ('children', 'standings')):
            raise ValueError('ESPN standings missing')
        data['standings'] = parse_standings(payload)
        data['standings_pending'] = False

    team_stamp = instant(data.get('teams_checked_at'))
    component('teams', not team_stamp or now - team_stamp >= timedelta(days=7), teams)
    fixture_stamp = instant(data.get('fixtures_checked_at'))
    component('fixtures', force or not fixture_stamp or fixture_stamp < boundary, fixtures)

    due = {}
    for match in events.values():
        kickoff = instant(match['date'])
        if match['completed'] or match.get('status_name') in TERMINAL or not match.get('time_valid', True):
            continue
        # Only known match windows get result checks, including extra time. Older
        # unresolved games are left to the daily correction pass.
        if not timedelta(hours=2, minutes=30) <= now - kickoff < timedelta(hours=8):
            continue
        previous = checks.get(match['id'], {})
        if previous.get('kickoff') != match['date']:
            previous = {}
        if previous.get('count', 0) >= MAX_RESULT_CHECKS:
            continue
        if previous.get('at') and now - instant(previous['at']) < timedelta(minutes=30):
            continue
        due[match['id']] = match
        checks[match['id']] = dict(kickoff=match['date'], at=now.isoformat(), count=previous.get('count', 0)+1)

    # Group checks into scoreboard-day requests, not one request per match. Include
    # the provider's US date when it differs around midnight.
    dates = set()
    for match in due.values() if data.get('fixtures_checked_at') != now.isoformat() else []:
        kickoff = instant(match['date'])
        for zone in (timezone.utc, ZoneInfo('America/New_York')):
            dates.add(kickoff.astimezone(zone).strftime('%Y%m%d'))
    for target in sorted(dates):
        attempted = True
        try:
            incoming = collect_events(fetch(base + '/scoreboard', dates=target, limit=1000), league)
            # Never store intermediate live scores from this result-only pass.
            for match in incoming:
                before = events.get(match['id'])
                if match['completed']:
                    events[match['id']] = match
                    if not before or not before['completed']:
                        data['standings_pending'] = True
                elif match.get('status_name') in TERMINAL:
                    events[match['id']] = match
            data['results_checked_at'] = now.isoformat()
            reasons.pop('results', None)
        except Exception as error:
            errors.append('results')
            reasons['results'] = failure_reason(error)
            logger.warning('Football %s results refresh failed: %s', league, reasons['results'])

    table_stamp = instant(data.get('standings_checked_at'))
    component('standings', force or not table_stamp or table_stamp < boundary or data.get('standings_pending'), standings)
    # Expire retry bookkeeping, and keep only the adjacent-year event window.
    data['events'] = [m for m in events.values() if now.year-1 <= instant(m['date']).year <= now.year+1]
    data['result_checks'] = {key: value for key, value in checks.items()
                             if value.get('at') and now - instant(value['at']) < timedelta(days=2)}
    data['refresh_attempts'] = retry
    outstanding = set(retry)
    if errors:
        outstanding.update(errors)
    data['polling_errors'] = sorted(outstanding)
    data['error_reasons'] = reasons
    return data, attempted, bool(outstanding)


def refresh(engine, now=None, fetch=espn):
    now = now or datetime.now(timezone.utc)
    failures = 0
    manual = False
    finished = False
    with engine.connect() as lock:
        if engine.dialect.name == 'postgresql':
            acquired = lock.execute(text('SELECT pg_try_advisory_lock(72841952)')).scalar()
            lock.commit()
            if not acquired:
                return 0
        try:
            with engine.begin() as db:
                lock_account(db, USERS[0])
                pending = db.execute(select(football_refresh).where(football_refresh.c.id == 1)).mappings().first()
                manual = bool(pending and pending['state'] in {'queued', 'running'})
                if manual:
                    db.execute(update(football_refresh).where(football_refresh.c.id == 1).values(state='running'))
            with engine.connect() as db:
                saved = {r['league']: dict(r) for r in db.execute(select(football_cache)).mappings()}
            def load(league):
                row = saved.get(league, {})
                old = json.loads(row['payload']) if row.get('payload') else {}
                return league, poll_league(league, old, now, fetch, force=manual)
            with ThreadPoolExecutor(max_workers=3) as pool:
                for league, (payload, attempted, failed) in pool.map(load, LEAGUES):
                    if not attempted:
                        continue
                    failures += int(failed)
                    values = dict(payload=json.dumps(payload), attempted_at=now.isoformat(),
                                  error=('Refresh failed: ' + '; '.join(sorted(set(payload.get('error_reasons', {}).values()))))[:160] if failed else None)
                    if payload.get('fixtures_checked_at'):
                        values['checked_at'] = payload['fixtures_checked_at']
                    with engine.begin() as db:
                        if league in saved:
                            db.execute(update(football_cache).where(football_cache.c.league == league).values(**values))
                        else:
                            db.execute(insert(football_cache).values(league=league, **values))
            finished = True
        finally:
            if manual:
                with engine.begin() as db:
                    db.execute(update(football_refresh).where(football_refresh.c.id == 1).values(
                        state='complete' if finished and not failures else 'failed',
                        finished_at=datetime.now(timezone.utc).isoformat()))
            if engine.dialect.name == 'postgresql':
                lock.execute(text('SELECT pg_advisory_unlock(72841952)'))
                lock.commit()
    return failures


def request_refresh(db, owner, now):
    """Called in a transaction. No provider requests occur in the web process."""
    lock_account(db, USERS[0])
    pending = db.execute(select(football_refresh).where(football_refresh.c.id == 1)).mappings().one()
    if pending['state'] in {'queued', 'running'}:
        return 'A football refresh is already queued or running.'
    if pending['requested_at'] and now - instant(pending['requested_at']) < timedelta(minutes=5):
        return 'Please wait five minutes between manual football refreshes.'
    db.execute(update(football_refresh).where(football_refresh.c.id == 1).values(
        state='queued', requested_at=now.isoformat(), requested_by=owner, finished_at=None))
    return 'Football refresh queued. The background worker checks within five minutes; reload to see the result.'


def view(db, zone, now=None):
    now = now or datetime.now(timezone.utc)
    datasets, teams, matches, cache_status = {}, {}, {}, []
    for row in db.execute(select(football_cache)).mappings():
        if row['league'] not in LEAGUES:
            continue
        payload = json.loads(row['payload']) if row['payload'] else {}
        datasets[row['league']] = payload
        checked = datetime.fromisoformat(row['checked_at']) if row['checked_at'] else None
        cache_status.append(dict(league=row['league'], name=LEAGUES[row['league']], checked=checked,
                                 stale=not checked or now - checked > timedelta(hours=26), error=row['error'], results_checked=instant(payload.get('results_checked_at')),
                                 attempted=instant(row['attempted_at']),
                                 standings_checked=instant(payload.get('standings_checked_at'))))
        for team in payload.get('teams', []):
            teams[team['id']] = team
        for event in payload.get('events', []):
            event = dict(event)
            for side in ('home', 'away'):
                teams.setdefault(event[side]['id'], event[side])
            event['kickoff'] = datetime.fromisoformat(event['date'].replace('Z', '+00:00')).astimezone(zone)
            matches[event['id']] = event
    teams.setdefault(DEFAULT_TEAM, dict(id=DEFAULT_TEAM, name='Beşiktaş', short='BES',
                     logo='https://a.espncdn.com/i/teamlogos/soccer/500/1895.png'))
    for league, name in LEAGUES.items():
        if not any(s['league'] == league for s in cache_status):
            cache_status.append(dict(league=league, name=name, checked=None, stale=True, error=None, attempted=None, results_checked=None, standings_checked=None))
    pending = db.execute(select(football_refresh).where(football_refresh.c.id == 1)).mappings().one()
    manual_status = dict(pending)
    manual_status['disabled'] = (pending['state'] in {'queued', 'running'} or bool(
        pending['requested_at'] and now - instant(pending['requested_at']) < timedelta(minutes=5)))
    manual_status['finished'] = instant(pending['finished_at'])
    elapsed = now - instant(pending['requested_at']) if pending['requested_at'] else timedelta(0)
    manual_status['delayed'] = pending['state'] == 'queued' and elapsed > timedelta(minutes=7)
    manual_status['stalled'] = pending['state'] == 'running' and elapsed > timedelta(minutes=20)
    return dict(manual_status=manual_status, datasets=datasets, team_options=sorted(teams.values(), key=lambda t:t['name'].casefold()),
                teams=teams, matches=sorted(matches.values(), key=lambda m:(m['kickoff'], m['id'])),
                cache_status=cache_status)


def team_summary(matches, team_id, now):
    selected = [m for m in matches if team_id in (m['home']['id'], m['away']['id'])]
    recent = sorted((m for m in selected if m['completed'] and m['home_score'] is not None
                     and m['away_score'] is not None), key=lambda m:m['kickoff'], reverse=True)[:5]
    for match in recent:
        side = 'home' if match['home']['id'] == team_id else 'away'
        other = 'away' if side == 'home' else 'home'
        # ESPN winner flags handle penalty shootouts; equal final scores are draws otherwise.
        if match[side + '_winner']:
            match['result'] = 'W'
        elif match[other + '_winner']:
            match['result'] = 'L'
        else:
            a, b = float(match[side + '_score']), float(match[other + '_score'])
            match['result'] = 'W' if a > b else 'L' if a < b else 'D'
    upcoming = [m for m in selected if not m['completed'] and m['state'] == 'pre'
                and m['status_name'] not in {'STATUS_POSTPONED', 'STATUS_CANCELED', 'STATUS_ABANDONED'}
                and m['kickoff'] >= now][:3]
    return dict(upcoming=upcoming, recent=recent, last=recent[0] if recent else None)
