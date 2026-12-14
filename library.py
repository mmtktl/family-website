"""Shared bookshelves with on-request Google Books/Open Library enrichment."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from html import unescape
import json
import logging
import os
import re
import time
import uuid
from urllib.parse import urlparse, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from sqlalchemy import select, insert, update, delete, func, text
from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, Response, session, url_for
from storage import books, book_metadata, shelves, bookcases, shelf_placements, library_state, lock_account, USERS

bp = Blueprint('library', __name__, url_prefix='/library')
logger = logging.getLogger(__name__)
STATUSES = {'to-read': 'To read', 'reading': 'Reading', 'finished': 'Finished'}
COLORS = ('sage', 'ochre', 'clay', 'ink', 'olive', 'plum')
SOURCE_NAMES = {'google': 'Google Books', 'openlibrary': 'Open Library', 'manual': 'Your description'}


def metadata_record(db, book_id):
    row = db.execute(select(book_metadata).where(book_metadata.c.book_id == book_id)).mappings().first()
    return (json.loads(row['sources']), row['summary_manual']) if row else ({}, False)


def save_metadata_record(db, book_id, sources, manual):
    values = dict(sources=json.dumps(sources), summary_manual=manual)
    if not db.execute(update(book_metadata).where(book_metadata.c.book_id == book_id).values(**values)).rowcount:
        db.execute(insert(book_metadata).values(book_id=book_id, **values))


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
    attribution = {r['book_id']: r for r in db.execute(select(book_metadata)).mappings()}
    for book in db.execute(select(*columns).order_by(books.c.position, books.c.id)).mappings():
        item = dict(book)
        item['color'] = COLORS[int(uuid.UUID(item['id'])) % len(COLORS)]
        item['binding'] = int(uuid.UUID(item['id'])) % 4
        item['has_cover'] = bool(item['cover_type'])
        meta = attribution.get(item['id'])
        sources = json.loads(meta['sources']) if meta else {}
        item['summary_manual'] = meta['summary_manual'] if meta else False
        # Existing cached descriptions/covers/ratings predate Google support
        # and were collected exclusively from Open Library.
        for field in ('summary', 'cover', 'rating'):
            item[field + '_source'] = SOURCE_NAMES.get(sources.get(field, 'openlibrary'), 'Saved metadata')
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
            db.execute(delete(book_metadata).where(book_metadata.c.book_id == book_id))
            db.execute(delete(books).where(books.c.id == book_id))
        elif action == 'edit':
            status = request.form.get('reading_status', 'to-read')
            title = request.form.get('title', '').strip()
            if not title or len(title) > 300 or status not in STATUSES:
                abort(400, 'Enter a title and valid reading status.')
            db.execute(update(books).where(books.c.id == book_id).values(title=title,
                authors=request.form.get('authors', '')[:500], notes=request.form.get('notes', '')[:1000], reading_status=status))
            if 'summary' in request.form:
                summary = request.form['summary'].strip()
                if len(summary) > 1400:
                    abort(400, 'Keep the description within 1,400 characters.')
                sources, _ = metadata_record(db, book_id)
                manual = request.form.get('summary_manual') == 'yes' or summary != book['summary']
                if summary != book['summary']:
                    sources['summary'] = 'manual'
                db.execute(update(books).where(books.c.id == book_id).values(summary=summary))
                save_metadata_record(db, book_id, sources, manual)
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
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected and urlparse(newurl).hostname != urlparse(req.full_url).hostname:
            redirected.remove_header('X-goog-api-key')
        return redirected


def allowed_url(url):
    p = urlparse(url)
    # Open Library redirects some covers to Internet Archive's image storage.
    host = p.hostname or ''
    trusted = host in {'openlibrary.org', 'covers.openlibrary.org', 'archive.org',
        'www.googleapis.com', 'books.google.com', 'books.googleusercontent.com'} or host.endswith('.archive.org')
    return p.scheme == 'https' and trusted and p.port in (None, 443) and not p.username


class OpenLibrary:
    """Bounded HTTP transport shared by providers (name retained for callers)."""
    def __init__(self):
        self.opener = build_opener(SafeRedirect())
        self.last = 0

    def get(self, url, binary=False):
        if not allowed_url(url):
            raise ValueError('Untrusted metadata URL')
        time.sleep(max(0, 1.05 - (time.monotonic() - self.last)))
        self.last = time.monotonic()
        req = Request(url, headers={'User-Agent': 'FamilyLibrary/1.0 (personal ISBN lookup)', 'Accept': 'image/jpeg,image/png' if binary else 'application/json'})
        key = os.environ.get('FAMILY_GOOGLE_BOOKS_API_KEY', '').strip()
        if key and not binary and urlparse(url).hostname == 'www.googleapis.com' and urlparse(url).path.startswith('/books/v1/'):
            req.add_header('X-Goog-Api-Key', key)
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


def positive_integer(value):
    return value if type(value) is int and 0 < value <= 2_147_483_647 else None


def add_rating(result, average, count):
    try:
        value = Decimal(str(average))
        if value.is_finite() and 0 <= value <= 5 and positive_integer(count):
            result.update(rating=value.quantize(Decimal('.01')), rating_count=count)
    except (ValueError, ArithmeticError):
        pass


def download_cover(result, url, client):
    if not isinstance(url, str) or not url:
        return
    url = 'https://' + url[7:] if url.startswith('http://') else url
    try:
        # Check here as well as in the real transport; never follow arbitrary
        # provider-supplied links to internal addresses or unrelated hosts.
        if allowed_url(url):
            result['cover'], result['cover_type'] = client.get(url, binary=True)
    except Exception:
        pass  # Another provider or a previously saved cover can fill the gap.


def fetch_google(isbn, client):
    payload = client.get('https://www.googleapis.com/books/v1/volumes?' + urlencode(
        {'q': 'isbn:' + isbn, 'maxResults': 5, 'printType': 'books'}))
    for item in payload.get('items', [])[:5]:
        info = item.get('volumeInfo', {})
        identifiers = set()
        for entry in info.get('industryIdentifiers', []):
            try:
                identifiers.add(isbn_number(entry.get('identifier')))
            except ValueError:
                pass
        if isbn not in identifiers:
            continue  # Do not silently attach a different edition/search hit.
        volume_id = item.get('id', '')
        if not info.get('description') and re.fullmatch(r'[A-Za-z0-9_-]{1,100}', volume_id):
            try:
                detail = client.get('https://www.googleapis.com/books/v1/volumes/' + volume_id)
                if detail.get('id') == volume_id:
                    # Detail responses sometimes contain fields omitted by search.
                    info = {**detail.get('volumeInfo', {}), **{k:v for k,v in info.items() if v}}
            except Exception:
                pass
        result = dict(title=plain(info.get('title'), 300),
            authors=', '.join(plain(a, 100) for a in info.get('authors', []))[:500],
            summary=plain(info.get('description'), 1400),
            published=plain(info.get('publishedDate'), 80), pages=positive_integer(info.get('pageCount')),
            source_url='https://books.google.com/books?' + urlencode({'vid': 'ISBN' + isbn}))
        add_rating(result, info.get('averageRating'), info.get('ratingsCount'))
        images = info.get('imageLinks') or {}
        download_cover(result, next((images[k] for k in ('large','medium','small','thumbnail','smallThumbnail') if images.get(k)), None), client)
        return {k:v for k,v in result.items() if v is not None and v != ''}
    return {}


def fetch_openlibrary(isbn, client, needed=None):
    needed = set(needed or ('title','authors','summary','published','pages','rating','cover'))
    entry, edition = {}, {}
    try:
        entry = client.get(f'https://openlibrary.org/api/books?bibkeys=ISBN:{isbn}&format=json&jscmd=data').get('ISBN:' + isbn) or {}
    except Exception:
        pass
    result = dict(title=plain(entry.get('title'), 300),
        authors=', '.join(plain(a.get('name'), 100) for a in entry.get('authors', []))[:500],
        published=plain(entry.get('publish_date'), 80), pages=positive_integer(entry.get('number_of_pages')))
    # The legacy Books endpoint can miss an ISBN that has an edition record.
    if not entry or needed.intersection({'summary', 'rating'}):
        try:
            edition = client.get(f'https://openlibrary.org/isbn/{isbn}.json')
            result['title'] = result['title'] or plain(edition.get('title'), 300)
            result['published'] = result['published'] or plain(edition.get('publish_date'), 80)
            result['pages'] = result['pages'] or positive_integer(edition.get('number_of_pages'))
            result['summary'] = plain(edition.get('description'), 1400)
        except Exception:
            pass
    if not entry and not edition:
        return {}
    work_key = next((w.get('key', '') for w in edition.get('works', []) if re.fullmatch(r'/works/OL\d+W', w.get('key', ''))), None)
    if work_key:
        if 'summary' in needed and not result.get('summary'):
            try:
                result['summary'] = plain(client.get('https://openlibrary.org' + work_key + '.json').get('description'), 1400)
            except Exception:
                pass
        if 'rating' in needed:
            try:
                ratings = client.get('https://openlibrary.org' + work_key + '/ratings.json').get('summary', {})
                add_rating(result, ratings.get('average'), ratings.get('count'))
            except Exception:
                pass
    if 'authors' in needed and not result['authors']:
        authors = []
        for author in edition.get('authors', [])[:2]:
            key = author.get('key', '')
            if re.fullmatch(r'/authors/OL\d+A', key):
                try:
                    authors.append(plain(client.get('https://openlibrary.org' + key + '.json').get('name'), 100))
                except Exception:
                    pass
        result['authors'] = ', '.join(a for a in authors if a)
    if 'cover' in needed:
        cover = entry.get('cover') or {}
        cover_url = cover.get('large') or cover.get('medium')
        if not cover_url:
            ids = edition.get('covers') or []
            if ids and positive_integer(ids[0]):
                cover_url = f'https://covers.openlibrary.org/b/id/{ids[0]}-L.jpg?default=false'
        download_cover(result, cover_url, client)
    result['source_url'] = f'https://openlibrary.org/isbn/{isbn}'
    return {k:v for k,v in result.items() if v is not None and v != ''}


def fetch_metadata(isbn, client):
    result, sources, warnings = {}, {}, []
    fields = {'title','authors','summary','published','pages','rating','cover'}
    try:
        result = fetch_google(isbn, client)
        sources = {k:'google' for k in result}
    except Exception:
        warnings.append('Google Books unavailable (access/quota); Open Library fallback used.')
    needed = fields - result.keys()
    if needed:
        try:
            fallback = fetch_openlibrary(isbn, client, needed)
            for key, value in fallback.items():
                if key not in result:
                    result[key], sources[key] = value, 'openlibrary'
        except Exception:
            warnings.append('Open Library fallback unavailable.')
    if not result.get('title') and not result.get('authors') and not result.get('summary'):
        raise ValueError('No matching ISBN metadata found. Enter details manually or try again later.')
    if not result.get('summary'):
        warnings.append('No new description found; saved text is kept. You can edit it manually.')
    result['_sources'] = sources
    return result, plain(' '.join(warnings), 180) or None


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
                    values = dict(values)
                    sources = values.pop('_sources', {})
                    # Never erase a saved field with an absent/empty response.
                    values = {k:v for k,v in values.items() if v is not None and v != ''}
                    values.update(metadata_state='ready', metadata_at=now.isoformat(), metadata_error=warning)
                except Exception as error:
                    failures += 1
                    logger.warning('Library metadata lookup failed (%s)', type(error).__name__)
                    values = dict(metadata_state='failed', metadata_error='Book lookup failed or ISBN not found. Your saved details are retained; try a manual refresh.', metadata_at=now.isoformat())
                    sources = {}
                with engine.begin() as db:
                    lock_account(db, USERS[0])
                    # Re-read after the HTTP calls so edits/removal during a
                    # lookup are respected, especially a newly pinned summary.
                    if not db.execute(select(books.c.id).where(books.c.id == book_id)).first():
                        continue
                    saved_sources, manual = metadata_record(db, book_id)
                    if manual:
                        values.pop('summary', None)
                    saved_sources.update({k:v for k,v in sources.items() if k in values})
                    # No resurrection if the book was removed while a lookup ran.
                    result = db.execute(update(books).where(books.c.id == book_id).values(**values))
                    if result.rowcount:
                        save_metadata_record(db, book_id, saved_sources, manual)
                        bump(db)
        finally:
            if engine.dialect.name == 'postgresql':
                lock.execute(text('SELECT pg_advisory_unlock(72841953)'))
                lock.commit()
    return failures
