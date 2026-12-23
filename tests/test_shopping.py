import unittest

from sqlalchemy import select

import test_app
from storage import initialize, shopping_list, books, shelves, library_state
from shopping import parse, MAX_LENGTH, MAX_ITEMS

SAMPLE = '''## Et, tavuk ve deniz ürünleri
- [ ] Antrikot veya rumpsteak (2 dilim)
- [x] Donuk karides

## Sebze, meyve ve otlar
- [ ] Maydonoz
- [ ] 2 salatalık, 2 domates, 1 havuç

## Süt ürünleri ve yumurta
- [ ] 400 g Handkäse
'''


class ShoppingTests(unittest.TestCase):
    setUpClass = classmethod(test_app.FamilyTests.setUpClass.__func__)
    get = test_app.FamilyTests.get
    post = test_app.FamilyTests.post
    csrf = test_app.FamilyTests.csrf
    login = test_app.FamilyTests.login

    def setUp(self):
        test_app.FamilyTests.setUp(self)
        self.login()

    def state(self):
        with self.app.extensions['database'].connect() as db:
            return dict(db.execute(select(shopping_list)).mappings().one())

    def change(self, action, revision=None, **data):
        return self.post('/shopping/' + action, dict(csrf_token=self.csrf('/shopping'),
            revision=self.state()['revision'] if revision is None else revision, **data))

    def test_paste_matches_sample_categories_unicode_and_checked_items(self):
        self.assertIn('What do we need?', self.get('/shopping').text)
        response = self.change('append', markdown='```markdown\r\n' + SAMPLE.replace('\n','\r\n') + '\r\n```')
        self.assertEqual(response.status_code, 303)
        groups = parse(self.state()['markdown'])
        self.assertEqual([s['title'] for s in groups], ['Et, tavuk ve deniz ürünleri','Sebze, meyve ve otlar','Süt ürünleri ve yumurta'])
        self.assertEqual(sum(len(s['items']) for s in groups), 5)
        self.assertTrue(groups[0]['items'][1]['checked'])
        page = self.get('/shopping').text
        self.assertIn('400 g Handkäse',page)
        self.assertIn('Append to list',page)
        self.assertIn('aria-current="page"',page)

    def test_append_keeps_items_and_their_completion_and_merges_repeated_categories(self):
        self.change('append', markdown=SAMPLE)
        self.change('append', markdown='## Sebze, meyve ve otlar\n- Havuç\n- [X] Limon')
        groups = parse(self.state()['markdown'])
        self.assertEqual(len(groups),3)
        self.assertEqual([i['text'] for i in groups[1]['items']][-2:],['Havuç','Limon'])
        self.assertTrue(groups[0]['items'][1]['checked'])
        self.change('append', markdown='Ekmek\n1. Zeytin')
        groups = parse(self.state()['markdown'])
        self.assertEqual(groups[-1]['title'],'Other items')
        self.assertEqual([i['text'] for i in groups[-1]['items']],['Ekmek','Zeytin'])

    def test_check_off_persists_and_is_shared_with_second_account(self):
        self.change('append', markdown='- Milk\n- Bread')
        self.assertEqual(self.change('toggle', line=0).status_code,303)
        self.assertTrue(parse(self.state()['markdown'])[0]['items'][0]['checked'])
        self.login(username='selisko', password=self.second_password)
        self.assertIn('aria-checked="true"', self.get('/shopping').text)
        self.change('toggle',line=0)
        self.assertFalse(parse(self.state()['markdown'])[0]['items'][0]['checked'])

    def test_ajax_toggle_returns_counts_and_rejects_stale_clear_and_toggle(self):
        self.change('append', markdown='- [ ] Milk\n- [x] Bread')
        version = self.state()['revision']
        token = self.csrf('/shopping')
        response = self.client.post('/shopping/toggle',data=dict(csrf_token=token,revision=version,line=0),
            headers={'Accept':'application/json'},base_url='https://localhost')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json,dict(revision=version+1,checked=True,completed=2,total=2))
        saved = self.state()
        stale = self.client.post('/shopping/toggle',data=dict(csrf_token=token,revision=version,line=0),
            headers={'Accept':'application/json'},base_url='https://localhost')
        self.assertEqual(stale.status_code,409)
        self.assertIn('shared list changed',stale.json['error'])
        self.assertEqual(self.change('clear',revision=version).status_code,409)
        self.assertEqual(self.state(),saved)

    def test_clear_empties_shared_list_and_allows_fresh_paste(self):
        self.change('append', markdown=SAMPLE)
        self.assertEqual(self.change('clear').status_code,303)
        self.assertEqual(self.state()['markdown'],'')
        self.assertIn('A fresh start',self.get('/shopping').text)
        self.change('append',markdown='- Apples')
        self.assertEqual(len(parse(self.state()['markdown'])[0]['items']),1)

    def test_stale_append_retains_draft_and_existing_list(self):
        version = self.state()['revision']
        self.change('append',markdown='- Milk')
        response = self.change('append',revision=version,markdown='- Bread & butter')
        self.assertEqual(response.status_code,409)
        self.assertIn('- Bread &amp; butter</textarea>',response.text)
        self.assertEqual(self.state()['markdown'],'- Milk')

    def test_login_csrf_and_error_responses_do_not_expose_private_list(self):
        self.change('append',markdown='- A private shopping item')
        for action in ('append','toggle','clear'):
            self.assertEqual(self.post('/shopping/'+action,dict(markdown='Bad',revision=self.state()['revision'],line=0)).status_code,400)
        self.post('/logout',dict(csrf_token=self.csrf('/shopping')))
        self.assertEqual(self.get('/shopping').status_code,302)
        for action in ('append','toggle','clear'):
            response = self.post('/shopping/'+action,{})
            self.assertEqual(response.status_code,302)
            self.assertNotIn('A private shopping item',response.text)

    def test_html_and_links_are_text_and_not_executed(self):
        self.change('append',markdown='## <script>alert(1)</script>\n- <img src=x onerror=alert(1)>\n- [click](javascript:alert(1))')
        page = self.get('/shopping').text
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;',page)
        self.assertIn('&lt;img src=x onerror=alert(1)&gt;',page)
        self.assertNotIn('<img src=x',page)
        self.assertNotIn('href="javascript:',page)

    def test_unicode_paste_exceeding_old_body_limit_is_supported(self):
        # URL-encoded body exceeds Library's 64 KiB limit as well as 4 KiB.
        markdown = '\n'.join('- [ ] ' + 'ş' * 100 for _ in range(120))
        self.assertEqual(self.change('append',markdown=markdown).status_code,303)
        self.assertEqual(len(parse(self.state()['markdown'])[0]['items']),120)

    def test_invalid_empty_oversized_and_too_many_items_keep_saved_list(self):
        self.change('append',markdown='- Milk')
        saved = self.state()
        for value in ('','## Empty\n- [ ]', 'x'*(MAX_LENGTH+1), '\n'.join('- Item' for _ in range(MAX_ITEMS+1))):
            self.assertEqual(self.change('append',markdown=value).status_code,400)
            self.assertEqual(self.state(),saved)
        self.assertEqual(self.change('toggle',line=-1).status_code,400)
        self.assertEqual(self.change('toggle',line='not-a-line').status_code,400)

    def test_schema_initialization_preserves_saved_items_and_revision(self):
        self.change('append',markdown=SAMPLE)
        saved = self.state()
        initialize(self.app.extensions['database'])
        initialize(self.app.extensions['database'])
        self.assertEqual(self.state(),saved)

    def test_library_forms_and_json_reorder_work_alongside_shopping(self):
        token = self.csrf('/library')
        self.assertEqual(self.post('/library/shelves',dict(csrf_token=token,name='Kitchen books')).status_code,303)
        engine = self.app.extensions['database']
        with engine.connect() as db:
            shelf = db.execute(select(shelves.c.id)).scalar_one()
        self.assertEqual(self.post('/library/books',dict(csrf_token=token,shelf_id=shelf,isbn='9780140328721')).status_code,303)
        with engine.connect() as db:
            book = db.execute(select(books.c.id)).scalar_one()
            version = db.execute(select(library_state.c.revision)).scalar_one()
        self.assertEqual(self.post(f'/library/books/{book}/edit',dict(csrf_token=token,revision=version,
            title='A kitchen book',authors='An author',notes='ş'*900,reading_status='reading')).status_code,303)
        with engine.connect() as db:
            version = db.execute(select(library_state.c.revision)).scalar_one()
        response = self.client.post('/library/order',json=dict(revision=version,shelves=[dict(id=shelf,books=[book])]),
            headers={'X-CSRF-Token':token},base_url='https://localhost')
        self.assertEqual(response.status_code,200)
        self.change('append',markdown='- Tomatoes')
        initialize(engine)
        with engine.connect() as db:
            self.assertEqual(db.execute(select(books.c.notes)).scalar_one(),'ş'*900)
        self.assertEqual(self.state()['markdown'],'- Tomatoes')

    def test_both_pages_keep_navigation_scripts_and_other_pages_keep_small_body_limit(self):
        for path in ('/shopping','/library'):
            page = self.get(path)
            self.assertIn('href="/shopping"',page.text)
            self.assertIn('href="/library"',page.text)
            self.assertIn("script-src 'self'",page.headers['Content-Security-Policy'])
        self.assertIn("script-src 'none'",self.get('/').headers['Content-Security-Policy'])
        self.assertEqual(self.post('/login',dict(csrf_token=self.csrf(),username='mmtktl',password='x'*5000)).status_code,413)
