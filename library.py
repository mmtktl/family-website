"""Shared, ordered bookshelves and strictly on-request Open Library enrichment."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from html import unescape
import json
import logging
import re
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, build_opener, HTTPRedirectHandler
from sqlalchemy import select, insert, update, delete, func, text
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, Response, session, url_for
from storage import books, shelves, bookcases, shelf_placements, library_state, lock_account, USERS

bp = Blueprint('library', __name__, url_prefix='/library')
logger = logging.getLogger(__name__)
STATUSES = {'to-read': 'To read', 'reading': 'Reading', 'finished': 'Finished'}
COLORS = ('sage', 'ochre', 'clay', 'ink', 'olive', 'plum')


def isbn_number(raw):
    value = re.sub(r'[\s-]', '', raw or '').upper()
    if re.fullmatch(r'\d{9}[\dX]', value):
        digits = [int(c) if c != 'X' else 10 for c in value]
        if sum((10-i)*n for i, n in enumerate(digits)) % 11:
            raise ValueError('That ISBN checksum is not valid. Check the number on the book.')
        base = '978' + value[:9]
        return base + str((-sum(int(c)*(1 if i % 2 == 0 else 3) for i, c in enumerate(base))) % 10)
    if re.fullmatch(r'97[89]\d{10}', value) and sum(int(c)*(1 if i % 2 == 0 else 3) for i,c in enumerate(value)) % 10 == 0:
        return value
    raise ValueError('Enter a valid ISBN-10 or ISBN-13, with or without hyphens.')


def engine():
    return current_app.extensions['database']


def revision(db):
    return db.execute(select(library_state.c.revision).where(library_state.c.id == 1)).scalar_one()


def check_revision(db, supplied):
    if str(revision(db)) != str(supplied):
        abort(409, 'The library changed in another tab. Reload before arranging books.')


def bump(db):
    db.execute(update(library_state).where(library_state.c.id == 1).values(revision=library_state.c.revision + 1))


def snapshot(db):
    columns = [c for c in books.c if c.name != 'cover']
    ordered = [dict(s, books=[]) for s in db.execute(select(shelves).order_by(shelves.c.position, shelves.c.id)).mappings()]
    by_id = {s['id']: s for s in ordered}
    for book in db.execute(select(*columns).order_by(books.c.position, books.c.id)).mappings():
        item = dict(book)
        item['color'] = COLORS[int(uuid.UUID(item['id'])) % len(COLORS)]
        item['binding'] = int(uuid.UUID(item['id'])) % 4
        item['has_cover'] = bool(item['cover_type'])
        by_id[item['shelf_id']]['books'].append(item)
    return ordered


@bp.get('')
def index():
    with engine().connect() as db:
        arranged = snapshot(db)
        version = revision(db)
        cases = [dict(c, shelves=[]) for c in db.execute(select(bookcases).order_by(bookcases.c.position, bookcases.c.id)).mappings()]
        by_case = {c['id']: c for c in cases}
        placement = dict(db.execute(select(shelf_placements.c.shelf_id, shelf_placements.c.bookcase_id)).all())
        for shelf in arranged:
            shelf['bookcase_id'] = placement[shelf['id']]
            shelf['bookcase_name'] = by_case[shelf['bookcase_id']]['name']
            by_case[shelf['bookcase_id']]['shelves'].append(shelf)
    flat = [b for s in arranged for b in s['books']]
    return render_template('library.html', active='library', today=datetime.now(),
        shelves=arranged, bookcases=cases, library_revision=version, book_count=len(flat),
        reading_count=sum(b['reading_status'] == 'reading' for b in flat), statuses=STATUSES)


@bp.post('/shelves')
def add_shelf():
    name = request.form.get('name', '').strip()
    if not 1 <= len(name) <= 80:
        abort(400, 'Give the shelf a name of 1–80 characters.')
    with engine().begin() as db:
        lock_account(db, USERS[0])
        count = db.execute(select(func.count()).select_from(shelves)).scalar_one()
        if count >= 30:
            abort(400, 'This library supports up to 30 shelves.')
        case_id = request.form.get('bookcase_id') or db.execute(select(bookcases.c.id).order_by(bookcases.c.position, bookcases.c.id)).scalar()
        if not db.execute(select(bookcases.c.id).where(bookcases.c.id == case_id)).first():
            abort(400, 'Choose an existing bookcase.')
        position = db.execute(select(func.coalesce(func.max(shelves.c.position), -1))).scalar_one() + 1
        shelf_id = str(uuid.uuid4())
        db.execute(insert(shelves).values(id=shelf_id, name=name, position=position))
        db.execute(insert(shelf_placements).values(shelf_id=shelf_id, bookcase_id=case_id))
        bump(db)
    flash('Your new shelf is ready.')
    return redirect(url_for('library.index')), 303


@bp.post('/bookcases')
def add_bookcase():
    name = request.form.get('name', '').strip()
    if not 1 <= len(name) <= 80:
        abort(400, 'Give the bookcase a name of 1–80 characters.')
    with engine().begin() as db:
        lock_account(db, USERS[0])
        if db.execute(select(func.count()).select_from(bookcases)).scalar_one() >= 8:
            abort(400, 'This library supports up to eight bookcases.')
        if db.execute(select(func.count()).select_from(shelves)).scalar_one() > 27:
            abort(400, 'Make room for three new shelves before adding a bookcase (30 shelves maximum).')
        case_id = str(uuid.uuid4())
        position = db.execute(select(func.coalesce(func.max(bookcases.c.position), -1))).scalar_one() + 1
        db.execute(insert(bookcases).values(id=case_id, name=name, position=position))
        start = db.execute(select(func.coalesce(func.max(shelves.c.position), -1))).scalar_one() + 1
        for i, label in enumerate(('Top shelf', 'Middle shelf', 'Bottom shelf')):
            shelf_id = str(uuid.uuid4())
            db.execute(insert(shelves).values(id=shelf_id, name=label, position=start+i))
            db.execute(insert(shelf_placements).values(shelf_id=shelf_id, bookcase_id=case_id))
        bump(db)
    flash('Bookcase added beside your collection, with three shelves ready for books.')
    return redirect(url_for('library.index')), 303


@bp.post('/bookcases/<case_id>')
def edit_bookcase(case_id):
    with engine().begin() as db:
        lock_account(db, USERS[0])
        check_revision(db, request.form.get('revision'))
        if not db.execute(select(bookcases.c.id).where(bookcases.c.id == case_id)).first():
            abort(404)
        action = request.form.get('action')
        if action == 'rename':
            name = request.form.get('name', '').strip()
            if not 1 <= len(name) <= 80:
                abort(400, 'Enter a bookcase name of 1–80 characters.')
            db.execute(update(bookcases).where(bookcases.c.id == case_id).values(name=name))
        elif action in {'left', 'right'}:
            ids = db.execute(select(bookcases.c.id).order_by(bookcases.c.position, bookcases.c.id)).scalars().all()
            i = ids.index(case_id)
            target = i + (-1 if action == 'left' else 1)
            if 0 <= target < len(ids):
                ids[i], ids[target] = ids[target], ids[i]
                for position, key in enumerate(ids):
                    db.execute(update(bookcases).where(bookcases.c.id == key).values(position=position))
        elif action == 'delete':
            ids = db.execute(select(shelf_placements.c.shelf_id).where(shelf_placements.c.bookcase_id == case_id)).scalars().all()
            if db.execute(select(books.c.id).where(books.c.shelf_id.in_(ids))).first():
                abort(400, 'Move the books before removing this bookcase.')
            if db.execute(select(func.count()).select_from(bookcases)).scalar_one() <= 1:
                abort(400, 'Keep at least one bookcase in your library.')
            db.execute(delete(shelf_placements).where(shelf_placements.c.bookcase_id == case_id))
            db.execute(delete(shelves).where(shelves.c.id.in_(ids)))
            db.execute(delete(bookcases).where(bookcases.c.id == case_id))
        else:
            abort(400)
        bump(db)
    return redirect(url_for('library.index')), 303


@bp.post('/shelves/<shelf_id>')
def edit_shelf(shelf_id):
    with engine().begin() as db:
        lock_account(db, USERS[0])
        check_revision(db, request.form.get('revision'))
        shelf = db.execute(select(shelves).where(shelves.c.id == shelf_id)).mappings().first()
        if not shelf:
            abort(404)
        action = request.form.get('action')
        if action == 'delete':
            if db.execute(select(books.c.id).where(books.c.shelf_id == shelf_id)).first():
                abort(400, 'Move the books before removing this shelf.')
            db.execute(delete(shelf_placements).where(shelf_placements.c.shelf_id == shelf_id))
            db.execute(delete(shelves).where(shelves.c.id == shelf_id))
        elif action == 'rename':
            name = request.form.get('name', '').strip()
            if not 1 <= len(name) <= 80:
                abort(400, 'Enter a shelf name of 1–80 characters.')
            db.execute(update(shelves).where(shelves.c.id == shelf_id).values(name=name))
        elif action in {'up', 'down'}:
            case_id = db.execute(select(shelf_placements.c.bookcase_id).where(shelf_placements.c.shelf_id == shelf_id)).scalar_one()
            ordered = db.execute(select(shelves.c.id).join(shelf_placements).where(shelf_placements.c.bookcase_id == case_id).order_by(shelves.c.position, shelves.c.id)).scalars().all()
            i = ordered.index(shelf_id)
            target = i + (-1 if action == 'up' else 1)
            if 0 <= target < len(ordered):
                ordered[i], ordered[target] = ordered[target], ordered[i]
                for pos, key in enumerate(ordered):
                    db.execute(update(shelves).where(shelves.c.id == key).values(position=pos))
        else:
            abort(400)
        bump(db)
    return redirect(url_for('library.index')), 303


@bp.post('/books')
def add_book():
    try:
        isbn = isbn_number(request.form.get('isbn'))
    except ValueError as error:
        flash(str(error))
        return redirect(url_for('library.index')), 303
    with engine().begin() as db:
        lock_account(db, USERS[0])
        shelf_id = request.form.get('shelf_id')
        if not db.execute(select(shelves.c.id).where(shelves.c.id == shelf_id)).first():
            abort(400, 'Choose an existing shelf.')
        if db.execute(select(func.count()).select_from(books)).scalar_one() >= 500:
            abort(400, 'This library supports up to 500 books.')
        position = db.execute(select(func.coalesce(func.max(books.c.position), -1)).where(books.c.shelf_id == shelf_id)).scalar_one()+1
        db.execute(insert(books).values(id=str(uuid.uuid4()), shelf_id=shelf_id, position=position,
            isbn=isbn, title=request.form.get('title', '').strip()[:300] or 'ISBN ' + isbn,
            authors='Author awaiting lookup', summary='', notes='', reading_status='to-read',
            metadata_state='queued', requested_at=datetime.now(timezone.utc).isoformat(), added_by=session['username']))
        bump(db)
    flash('Book added. Cover and details are queued for lookup; refresh this page shortly.')
    return redirect(url_for('library.index')), 303


@bp.post('/order')
def reorder():
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('shelves'), list):
        abort(400)
    with engine().begin() as db:
        lock_account(db, USERS[0])
        check_revision(db, data.get('revision'))
        actual_shelves = set(db.execute(select(shelves.c.id)).scalars())
        actual_books = set(db.execute(select(books.c.id)).scalars())
        proposed_shelves, proposed_books = [], []
        for shelf in data['shelves']:
            if not isinstance(shelf, dict) or not isinstance(shelf.get('id'), str) or not isinstance(shelf.get('books'), list) or not all(isinstance(b, str) for b in shelf['books']):
                abort(400)
            proposed_shelves.append(shelf['id'])
            proposed_books.extend(shelf['books'])
        if (len(proposed_shelves) != len(set(proposed_shelves)) or set(proposed_shelves) != actual_shelves
                or len(proposed_books) != len(set(proposed_books)) or set(proposed_books) != actual_books):
            abort(400, 'The arrangement must include each shelf and book exactly once.')
        for pos, shelf in enumerate(data['shelves']):
            db.execute(update(shelves).where(shelves.c.id == shelf['id']).values(position=pos))
            for i, book_id in enumerate(shelf['books']):
                db.execute(update(books).where(books.c.id == book_id).values(shelf_id=shelf['id'], position=i))
        bump(db)
        version = revision(db)
    return {'revision': version}


@bp.post('/books/<book_id>/<action>')
def edit_book(book_id, action):
    with engine().begin() as db:
        lock_account(db, USERS[0])
        check_revision(db, request.form.get('revision'))
        book = db.execute(select(books).where(books.c.id == book_id)).mappings().first()
        if not book:
            abort(404)
        if action == 'refresh':
            now = datetime.now(timezone.utc)
            if book['metadata_state'] in {'queued', 'fetching'}:
                flash('This book is already waiting for metadata.')
            elif book['requested_at'] and now - datetime.fromisoformat(book['requested_at']) < timedelta(minutes=5):
                flash('Please wait five minutes between metadata lookups for the same book.')
            else:
                db.execute(update(books).where(books.c.id == book_id).values(metadata_state='queued', requested_at=now.isoformat(), metadata_error=None))
                flash('Metadata refresh queued. The saved cover and details stay visible until it finishes.')
        elif action == 'delete':
            if request.form.get('confirm') != 'yes':
                abort(400, 'Confirm removal of this book.')
            db.execute(delete(books).where(books.c.id == book_id))
        elif action == 'edit':
            status = request.form.get('reading_status', 'to-read')
            title = request.form.get('title', '').strip()
            if not title or len(title) > 300 or status not in STATUSES:
                abort(400, 'Enter a title and valid reading status.')
            db.execute(update(books).where(books.c.id == book_id).values(title=title,
                authors=request.form.get('authors', '')[:500], notes=request.form.get('notes', '')[:1000], reading_status=status))
        elif action == 'move':
            shelf_id = request.form.get('shelf_id')
            if not db.execute(select(shelves.c.id).where(shelves.c.id == shelf_id)).first():
                abort(400)
            try:
                position = max(0, int(request.form.get('position', '1')) - 1)
            except ValueError:
                abort(400)
            ids = db.execute(select(books.c.id).where(books.c.shelf_id == shelf_id, books.c.id != book_id).order_by(books.c.position, books.c.id)).scalars().all()
            ids.insert(min(position, len(ids)), book_id)
            for i, key in enumerate(ids):
                db.execute(update(books).where(books.c.id == key).values(shelf_id=shelf_id, position=i))
        else:
            abort(404)
        bump(db)
    return redirect(url_for('library.index')), 303


@bp.get('/books/<book_id>/cover')
def cover(book_id):
    with engine().connect() as db:
        result = db.execute(select(books.c.cover, books.c.cover_type).where(books.c.id == book_id)).first()
    if not result or not result.cover:
        abort(404)
    return Response(result.cover, mimetype=result.cover_type, headers={'X-Content-Type-Options': 'nosniff'})


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not allowed_url(newurl):
            raise ValueError('Untrusted metadata redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def allowed_url(url):
    p = urlparse(url)
    # Open Library redirects some covers to Internet Archive's image storage.
    host = p.hostname or ''
    trusted = host in {'openlibrary.org', 'covers.openlibrary.org', 'archive.org'} or host.endswith('.archive.org')
    return p.scheme == 'https' and trusted and p.port in (None, 443) and not p.username


class OpenLibrary:
    def __init__(self):
        self.opener = build_opener(SafeRedirect())
        self.last = 0

    def get(self, url, binary=False):
        if not allowed_url(url):
            raise ValueError('Untrusted metadata URL')
        time.sleep(max(0, 1.05 - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        req = Request(url, headers={'User-Agent': 'FamilyLibrary/1.0 (personal ISBN lookup)', 'Accept': 'image/jpeg,image/png' if binary else 'application/json'})
        with self.opener.open(req, timeout=12) as response:
            payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            raise ValueError('Oversized metadata response')
        if not binary:
            return json.loads(payload)
        if payload.startswith(b'\xff\xd8\xff'):
            return payload, 'image/jpeg'
        if payload.startswith(b'\x89PNG\r\n\x1a\n'):
            return payload, 'image/png'
        raise ValueError('Invalid cover image')


def plain(value, limit):
    if isinstance(value, dict):
        value = value.get('value', '')
    return unescape(re.sub(r'<[^>]+>', '', str(value or '')))[:limit].strip()


def fetch_metadata(isbn, client):
    entry = client.get(f'https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data').get('ISBN:' + isbn)
    if not entry:
        raise ValueError('No metadata found for this ISBN. You can enter the title and author yourself.')
    result = dict(title=plain(entry.get('title'), 300) or 'ISBN ' + isbn,
        authors=', '.join(plain(a.get('name'), 100) for a in entry.get('authors', []))[:500] or 'Unknown author',
        published=plain(entry.get('publish_date'), 80), pages=entry.get('number_of_pages'),
        source_url=f'https://openlibrary.org/isbn/{isbn}', summary='', rating=None, rating_count=None)
    warnings = []
    try:
        edition = client.get(f'https://openlibrary.org/isbn/{isbn}.json')
        result['summary'] = plain(edition.get('description'), 1400)
        work_key = next((w.get('key', '') for w in edition.get('works', []) if re.fullmatch(r'/works/OL\d+W', w.get('key', ''))), None)
        if work_key:
            work = client.get('https://openlibrary.org' + work_key + '.json')
            result['summary'] = result['summary'] or plain(work.get('description'), 1400)
            ratings = client.get('https://openlibrary.org' + work_key + '/ratings.json').get('summary', {})
            average, count = ratings.get('average'), ratings.get('count')
            if average is not None and 0 <= float(average) <= 5 and isinstance(count, int) and count >= 0:
                result.update(rating=Decimal(str(average)).quantize(Decimal('.01')), rating_count=count)
    except Exception:
        warnings.append('Some description or rating details were unavailable.')
    cover_url = entry.get('cover', {}).get('large') or entry.get('cover', {}).get('medium')
    if cover_url:
        try:
            cover_url = 'https://' + cover_url[7:] if cover_url.startswith('http://') else cover_url
            result['cover'], result['cover_type'] = client.get(cover_url, binary=True)
        except Exception:
            warnings.append('Cover download unavailable; the saved cover is retained.')
    return result, ' '.join(warnings) or None


def refresh(engine, fetch=fetch_metadata, now=None):
    """Consume only explicit additions/manual requests. Never re-poll ready books."""
    now = now or datetime.now(timezone.utc)
    failures = 0
    client = OpenLibrary()
    with engine.connect() as lock:
        if engine.dialect.name == 'postgresql':
            acquired = lock.execute(text('SELECT pg_try_advisory_lock(72841953)')).scalar()
            lock.commit()
            if not acquired:
                return 0
        try:
            with engine.connect() as db:
                queued = db.execute(select(books.c.id, books.c.isbn).where(books.c.metadata_state.in_(['queued', 'fetching'])).order_by(books.c.requested_at).limit(5)).all()
            for book_id, isbn in queued:
                with engine.begin() as db:
                    db.execute(update(books).where(books.c.id == book_id).values(metadata_state='fetching'))
                try:
                    values, warning = fetch(isbn, client)
                    values.update(metadata_state='ready', metadata_at=now.isoformat(), metadata_error=warning)
                except Exception as error:
                    failures += 1
                    logger.warning('Library metadata lookup failed (%s)', type(error).__name__)
                    values = dict(metadata_state='failed', metadata_error='Book lookup failed or ISBN not found. Your saved details are retained; try a manual refresh.', metadata_at=now.isoformat())
                with engine.begin() as db:
                    lock_account(db, USERS[0])
                    # No resurrection if the book was removed while a lookup ran.
                    result = db.execute(update(books).where(books.c.id == book_id).values(**values))
                    if result.rowcount:
                        bump(db)
        finally:
            if engine.dialect.name == 'postgresql':
                lock.execute(text('SELECT pg_advisory_unlock(72841953)'))
                lock.commit()
    return failures
