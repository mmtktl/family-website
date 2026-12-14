import json
from datetime import datetime, timezone, timedelta
from unittest.mock import Mock, patch
import unittest
from sqlalchemy import select, update
import test_app
from storage import books, shelves, bookcases, shelf_placements, library_state, initialize
from library import isbn_number, refresh, fetch_metadata, allowed_url


class LibraryTests(unittest.TestCase):
    setUpClass = classmethod(test_app.FamilyTests.setUpClass.__func__)
    get = test_app.FamilyTests.get
    post = test_app.FamilyTests.post
    csrf = test_app.FamilyTests.csrf
    login = test_app.FamilyTests.login

    def setUp(self):
        test_app.FamilyTests.setUp(self)
        self.engine=self.app.extensions['database']
        self.login()

    def rows(self, table):
        with self.engine.connect() as db:
            return [dict(r) for r in db.execute(select(table)).mappings()]

    def version(self):
        return self.rows(library_state)[0]['revision']

    def shelf(self, name='Favourites'):
        self.assertEqual(self.post('/library/shelves',dict(csrf_token=self.csrf('/library'), name=name)).status_code,303)
        return next(s['id'] for s in self.rows(shelves) if s['name']==name)

    def book(self, shelf, isbn='9780140328721'):
        self.assertEqual(self.post('/library/books',dict(csrf_token=self.csrf('/library'),shelf_id=shelf,isbn=isbn)).status_code,303)
        return self.rows(books)[-1]['id']

    def change(self, id, action, **data):
        return self.post(f'/library/books/{id}/{action}',dict(csrf_token=self.csrf('/library'),revision=self.version(),**data))

    def test_isbn_validation_and_normalization(self):
        self.assertEqual(isbn_number('0-14-032872-6'),'9780140328721')
        self.assertEqual(isbn_number('978-0-14-032872-1'),'9780140328721')
        for value in ('9780140328722','hello','014032872X','1234','9999999999999'):
            with self.assertRaises(ValueError): isbn_number(value)

    def test_auth_csrf_and_empty_library(self):
        self.assertIn('Every collection starts with a shelf',self.get('/library').text)
        self.assertEqual(self.post('/library/shelves',{'name':'bad'}).status_code,400)
        self.post('/logout',dict(csrf_token=self.csrf('/library')))
        self.assertEqual(self.get('/library').status_code,302)

    def test_add_and_browse_do_not_fetch_metadata(self):
        with patch('library.OpenLibrary.get',side_effect=AssertionError('No network during browsing')):
            id=self.book(self.shelf())
            self.assertIn('Details queued',self.get('/library').text)
        self.assertEqual(self.rows(books)[0]['metadata_state'],'queued')
        self.assertEqual(self.get(f'/library/books/{id}/cover').status_code,404)

    def test_reorder_persists_across_shelves_and_rejects_stale_or_partial_layout(self):
        a,b=self.shelf('A'),self.shelf('B')
        first,second=self.book(a),self.book(a)
        data=dict(revision=self.version(),shelves=[dict(id=a,books=[second]),dict(id=b,books=[first])])
        token=self.csrf('/library')
        response=self.client.post('/library/order',json=data,headers={'X-CSRF-Token':token},base_url='https://localhost')
        self.assertEqual(response.status_code,200)
        saved={r['id']:r for r in self.rows(books)}
        self.assertEqual(saved[first]['shelf_id'],b)
        self.assertEqual(saved[second]['position'],0)
        self.assertEqual(self.client.post('/library/order',json=data,headers={'X-CSRF-Token':token},base_url='https://localhost').status_code,409)
        data['revision']=self.version();data['shelves'][0]['books']=[]
        self.assertEqual(self.client.post('/library/order',json=data,headers={'X-CSRF-Token':token},base_url='https://localhost').status_code,400)
        self.assertEqual(self.client.post('/library/order',json=data,base_url='https://localhost').status_code,400)

    def test_manual_move_edit_and_delete_book(self):
        a,b=self.shelf('A'),self.shelf('B');id=self.book(a)
        self.assertEqual(self.change(id,'move',shelf_id=b,position='1').status_code,303)
        self.assertEqual(self.rows(books)[0]['shelf_id'],b)
        notes = '<script>not executable</script>' + 'ş' * 900
        self.assertEqual(self.change(id,'edit',title='Our book',authors='An author',notes=notes,reading_status='reading').status_code,303)
        self.assertEqual(self.rows(books)[0]['notes'], notes)
        page=self.get('/library').text
        self.assertIn('Reading',page)
        self.assertEqual(self.rows(books)[0]['reading_status'],'reading')
        self.assertIn('&lt;script&gt;',page)
        self.assertEqual(self.change(id,'delete').status_code,400)
        self.assertEqual(self.change(id,'delete',confirm='yes').status_code,303)
        self.assertEqual(self.rows(books),[])

    def test_shelf_removal_requires_empty_shelf(self):
        s=self.shelf();self.book(s)
        self.assertEqual(self.post(f'/library/shelves/{s}',dict(csrf_token=self.csrf('/library'),revision=self.version(),action='delete')).status_code,400)

    def test_bookcases_persist_placement_order_and_protect_books(self):
        original = self.rows(bookcases)[0]['id']
        shelf = self.shelf('Original shelf')
        book = self.book(shelf)
        self.assertEqual(self.post('/library/bookcases', dict(csrf_token=self.csrf('/library'),name='Reading corner')).status_code,303)
        new_case = next(c['id'] for c in self.rows(bookcases) if c['id'] != original)
        rows = [p['shelf_id'] for p in self.rows(shelf_placements) if p['bookcase_id'] == new_case]
        self.assertEqual(len(rows),3)
        self.assertEqual(self.change(book,'move',shelf_id=rows[0],position=1).status_code,303)
        data = dict(csrf_token=self.csrf('/library'),revision=self.version(),action='delete')
        self.assertEqual(self.post('/library/bookcases/'+new_case,data).status_code,400)
        data.update(action='left')
        self.assertEqual(self.post('/library/bookcases/'+new_case,data).status_code,303)
        self.assertLess(next(c['position'] for c in self.rows(bookcases) if c['id']==new_case), next(c['position'] for c in self.rows(bookcases) if c['id']==original))
        self.assertEqual(self.post('/library/bookcases/'+new_case,data).status_code,409)
        self.assertEqual(self.change(book,'move',shelf_id=shelf,position=1).status_code,303)
        data.update(action='delete',revision=self.version())
        self.assertEqual(self.post('/library/bookcases/'+new_case,data).status_code,303)
        self.assertEqual(len(self.rows(bookcases)),1)
        self.assertEqual(self.rows(books)[0]['shelf_id'],shelf)

    def test_additive_bookcase_upgrade_preserves_books_and_is_idempotent(self):
        shelf = self.shelf('Existing shelf'); book = self.book(shelf)
        with self.engine.begin() as db:
            db.execute(shelf_placements.delete())
            db.execute(bookcases.delete())
        initialize(self.engine)
        initialize(self.engine)
        self.assertEqual(len(self.rows(bookcases)),1)
        self.assertEqual(len(self.rows(shelf_placements)),1)
        self.assertEqual(self.rows(books)[0]['id'],book)
        self.assertEqual(self.rows(books)[0]['shelf_id'],shelf)
        self.assertEqual(self.get('/library').status_code,200)

    def test_worker_fetches_once_only_and_stores_cover_locally(self):
        id=self.book(self.shelf())
        fetch=Mock(return_value=(dict(title='Matilda',authors='Roald Dahl',summary='A remarkable young reader.',cover=b'\xff\xd8\xfftest',cover_type='image/jpeg'),None))
        self.assertEqual(refresh(self.engine,fetch),0)
        self.assertEqual(refresh(self.engine,fetch),0)
        self.assertEqual(fetch.call_count,1)
        self.assertIn('Matilda',self.get('/library').text)
        self.assertEqual(self.get(f'/library/books/{id}/cover').data,b'\xff\xd8\xfftest')
        with self.engine.begin() as db:
            db.execute(update(books).values(requested_at=(datetime.now(timezone.utc)-timedelta(minutes=6)).isoformat()))
        self.change(id,'refresh')
        self.assertEqual(refresh(self.engine,fetch),0)
        self.assertEqual(fetch.call_count,2)

    def test_failed_refresh_does_not_destroy_existing_details_or_retry_automatically(self):
        id=self.book(self.shelf())
        refresh(self.engine,Mock(return_value=(dict(title='Saved title',authors='Saved author',summary='Summary'),None)))
        with self.engine.begin() as db:
            db.execute(update(books).values(metadata_state='queued'))
        fetch=Mock(side_effect=ValueError('not found'))
        self.assertEqual(refresh(self.engine,fetch),1)
        self.assertEqual(refresh(self.engine,fetch),0)
        self.assertEqual(fetch.call_count,1)
        self.assertEqual(self.rows(books)[0]['title'],'Saved title')

    def test_provider_parses_source_labelled_rating_and_validates_urls(self):
        client=Mock()
        client.get.side_effect=[{'ISBN:9780140328721':dict(title='Matilda',authors=[dict(name='Roald Dahl')],cover={'large':'https://covers.openlibrary.org/b/id/1-L.jpg'})},
            {'works':[{'key':'/works/OL1W'}]}, {'description':{'value':'<b>A story</b>'}}, {'summary':{'average':4.2,'count':123}}, (b'\xff\xd8\xff','image/jpeg')]
        result,warning=fetch_metadata('9780140328721',client)
        self.assertEqual(result['summary'],'A story')
        self.assertEqual(result['rating_count'],123)
        self.assertIsNone(warning)
        self.assertTrue(allowed_url('https://archive.org/download/cover.jpg'))
        self.assertTrue(allowed_url('https://ia800100.us.archive.org/cover.jpg'))
        for url in ('http://openlibrary.org/x','https://evil.example/x','https://archive.org.evil/x','https://openlibrary.org.evil/x','https://openlibrary.org:8443/x'):
            self.assertFalse(allowed_url(url))
