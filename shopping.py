"""A shared Markdown shopping checklist; all content is rendered as escaped text."""
from datetime import datetime
import re
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from sqlalchemy import select, update

from storage import USERS, lock_account, shopping_list

bp = Blueprint('shopping', __name__, url_prefix='/shopping')
MAX_LENGTH = 20_000
MAX_ITEMS = 500
HEADING = re.compile(r'^\s{0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$')
ITEM = re.compile(r'^\s*(?:[-*+]|\d+[.)])[ \t]+(?:\[([ xX])\][ \t]*)?(.+?)\s*$')
BARE_TASK = re.compile(r'^\s*\[([ xX])\][ \t]+(.+?)\s*$')


def parse(markdown):
    """Recognize headings, task/bullet/numbered lists, and one item per line.

    Line numbers identify the original text to toggle. Repeated headings share
    one visual category without reordering or rewriting the saved Markdown.
    Raw HTML, links and other unsupported inline syntax stay literal text.
    """
    sections = {}
    heading = 'Other items'
    for line, raw in enumerate(markdown.splitlines()):
        text = raw.strip()
        if not text or re.fullmatch(r'(?:-{3,}|\*{3,}|_{3,})', text):
            continue
        if re.fullmatch(r'(?:(?:[-*+]|\d+[.)])\s+)?\[[ xX]\]\s*', text):
            continue
        match = HEADING.match(raw)
        if match:
            heading = match[1]
            continue
        match = ITEM.match(raw) or BARE_TASK.match(raw)
        checked = bool(match and (match[1] or '').lower() == 'x')
        label = match[2] if match else text
        section = sections.setdefault(heading, dict(title=heading, items=[]))
        section['items'].append(dict(line=line, text=label, checked=checked))
    return list(sections.values())


def clean(markdown):
    value = markdown.replace('\r\n', '\n').replace('\r', '\n').strip()
    fenced = re.fullmatch(r'```(?:markdown|md)?[ \t]*\n(.*?)\n```', value, re.S | re.I)
    return fenced[1].strip() if fenced else value


def validate(markdown):
    if len(markdown) > MAX_LENGTH:
        abort(400, 'The list can contain up to 20,000 characters. Clear it or paste a smaller list.')
    items = [item for section in parse(markdown) for item in section['items']]
    if not items:
        abort(400, 'Paste at least one shopping item before adding to the list.')
    if len(items) > MAX_ITEMS:
        abort(400, 'The shopping list can contain up to 500 items.')
    return items


def engine():
    return current_app.extensions['database']


def state(db):
    return db.execute(select(shopping_list).where(shopping_list.c.id == 1)).mappings().one()


def check_revision(row):
    if str(row['revision']) != request.form.get('revision'):
        abort(409, 'The shared list changed in another tab or account.')


def save(db, markdown):
    db.execute(update(shopping_list).where(shopping_list.c.id == 1).values(
        markdown=markdown, revision=shopping_list.c.revision + 1))


def render_page(error=None, draft=''):
    with engine().connect() as db:
        row = dict(state(db))
    sections = parse(row['markdown'])
    total = sum(len(section['items']) for section in sections)
    checked = sum(item['checked'] for section in sections for item in section['items'])
    return render_template('shopping.html', active='shopping', sections=sections,
        revision=row['revision'], total=total, checked=checked,
        error=error, draft=draft, today=datetime.now(ZoneInfo(current_app.config['TIMEZONE'])))


@bp.errorhandler(400)
@bp.errorhandler(409)
def form_error(error):
    # CSRF checks run before authentication; an anonymous bad POST must not
    # render the private list as part of its error response.
    if session.get('username') not in USERS:
        return redirect(url_for('login'))
    message = error.description
    if request.accept_mimetypes.best == 'application/json':
        if error.code == 409:
            message += ' Reload this page to see the latest list before trying again.'
        return {'error': message}, error.code
    if error.code == 409:
        message += ' The latest list is shown below; your pasted text is kept. Please try again.'
    return render_page(message, request.form.get('markdown', '')), error.code


@bp.get('')
def index():
    return render_page()


@bp.post('/append')
def append():
    draft = clean(request.form.get('markdown', ''))
    added = len(validate(draft))
    with engine().begin() as db:
        lock_account(db, USERS[0])
        row = state(db)
        check_revision(row)
        if row['markdown'] and not HEADING.match(draft.splitlines()[0]):
            # Bare appended items should not inherit the last pasted category.
            draft = '## Other items\n' + draft
        merged = row['markdown'].rstrip() + ('\n\n' if row['markdown'] else '') + draft
        validate(merged)
        save(db, merged)
    flash(f'{added} item{"s" if added != 1 else ""} added to your shopping list.')
    return redirect(url_for('shopping.index')), 303


@bp.post('/toggle')
def toggle():
    try:
        line = int(request.form.get('line', ''))
    except ValueError:
        abort(400, 'Choose an item from the list.')
    with engine().begin() as db:
        lock_account(db, USERS[0])
        row = state(db)
        check_revision(row)
        items = [item for section in parse(row['markdown']) for item in section['items']]
        item = next((item for item in items if item['line'] == line), None)
        if item is None:
            abort(400, 'That shopping item is no longer available.')
        lines = row['markdown'].splitlines()
        lines[line] = f'- [{" " if item["checked"] else "x"}] {item["text"]}'
        markdown = '\n'.join(lines)
        validate(markdown)
        save(db, markdown)
        version = row['revision'] + 1
    if request.accept_mimetypes.best == 'application/json':
        return dict(revision=version, checked=not item['checked'],
            completed=sum(i['checked'] for i in items) + (-1 if item['checked'] else 1), total=len(items))
    return redirect(url_for('shopping.index')), 303


@bp.post('/clear')
def clear():
    with engine().begin() as db:
        lock_account(db, USERS[0])
        check_revision(state(db))
        save(db, '')
    flash('Shopping list cleared. Ready for your next shop.')
    return redirect(url_for('shopping.index')), 303
