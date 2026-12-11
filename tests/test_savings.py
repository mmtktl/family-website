from datetime import datetime, timezone
from decimal import Decimal
import json
import uuid
from unittest.mock import patch
from sqlalchemy import insert, select
import unittest
import test_app
from storage import trades, quotes
from portfolio import dashboard, money, allocation
from prices import refresh, yahoo_quote


class SavingsTests(unittest.TestCase):
    setUpClass = classmethod(test_app.FamilyTests.setUpClass.__func__)
    get = test_app.FamilyTests.get
    post = test_app.FamilyTests.post
    csrf = test_app.FamilyTests.csrf
    login = test_app.FamilyTests.login
    def setUp(self):
        test_app.FamilyTests.setUp(self)
        self.login()
        self.engine = self.app.extensions['database']
        self.addCleanup(self.engine.dispose)

    def trade(self, **changes):
        data = dict(csrf_token=self.csrf('/savings'), trade_id=str(uuid.uuid4()),
                    ticker='AAPL', currency='USD', side='buy', quantity='10', price='100', day='2025-01-01')
        data.update(changes)
        self.assertEqual(self.post('/savings/trades', data).status_code, 303)
        return data

    def state(self, user='all'):
        with self.engine.connect() as db:
            return dashboard(db, user)

    def test_partial_sale_realized_unrealized_and_closed_position(self):
        self.trade()
        self.trade(side='sell', quantity='5', price='120', day='2025-01-02')
        now = datetime.now(timezone.utc).isoformat()
        with self.engine.begin() as db:
            db.execute(insert(quotes).values(ticker='AAPL', currency='USD', price=130, market_time=now, checked_at=now))
        state = self.state()
        p = state['positions'][0]
        self.assertEqual((p['quantity'], p['cost'], p['realized'], p['unrealized']), (5, 500, 100, 150))
        self.assertEqual(state['summaries']['USD']['value'], 650)
        self.assertIn('Our savings', self.get('/savings').text)
        self.trade(side='sell', quantity='5', price='80', day='2025-01-03')
        p = self.state()['positions'][0]
        self.assertEqual((p['quantity'], p['cost'], p['realized']), (0, 0, 0))

    def test_oversell_and_backdated_sell_are_atomic(self):
        self.trade()
        self.trade(side='sell', quantity='11')
        self.trade(side='sell', quantity='1', day='2024-01-01')
        self.assertEqual(len(self.state()['trades']), 1)

    def test_decimal_validation_and_idempotent_submission(self):
        for value in ('NaN', 'Infinity', '-1', '0', '1e100', '0.000000001', 'no'):
            self.trade(quantity=value)
        self.assertEqual(len(self.state()['trades']), 0)
        data = self.trade(quantity='0.5', price='0.2')
        self.post('/savings/trades', data)
        self.assertEqual(len(self.state()['trades']), 1)
        self.assertEqual(self.state()['positions'][0]['cost'], Decimal('0.1'))

    def test_two_users_filter_ownership_and_currencies(self):
        self.trade()
        trade_id = self.state()['trades'][0]['id']
        self.post('/logout', {'csrf_token': self.csrf('/savings')})
        self.assertEqual(self.login(username='selisko', password=self.second_password).status_code, 302)
        self.trade(ticker='VWCE.DE', currency='EUR', quantity='2', price='90')
        self.assertEqual(len(self.state()['summaries']), 2)
        self.assertEqual(len(self.state('mmtktl')['trades']), 1)
        self.assertEqual(len(self.state('selisko')['trades']), 1)
        response = self.post(f'/savings/trades/{trade_id}/delete', dict(csrf_token=self.csrf('/savings'), confirm='yes', revision='1'))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.get('/savings?user=selisko').status_code, 200)
        self.assertEqual(self.get('/savings?user=unknown').status_code, 400)

    def test_correction_delete_and_stale_revision(self):
        data = self.trade()
        trade_id = data['trade_id']
        response = self.post(f'/savings/trades/{trade_id}/edit', dict(data, revision='1', quantity='12'))
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.state()['positions'][0]['quantity'], 12)
        self.assertEqual(self.post(f'/savings/trades/{trade_id}/edit', dict(data, revision='1')).status_code, 409)
        self.trade(side='sell', quantity='5', day='2025-01-02')
        self.post(f'/savings/trades/{trade_id}/delete', dict(csrf_token=self.csrf('/savings'), revision='2', confirm='yes'))
        self.assertEqual(len(self.state()['trades']), 2)
        sell_id = self.state()['trades'][0]['id']
        self.post(f'/savings/trades/{sell_id}/delete', dict(csrf_token=self.csrf('/savings'), revision='1', confirm='yes'))
        self.assertEqual(len(self.state()['trades']), 1)

    def test_quote_failure_retains_price_and_currency_mismatch_is_incomplete(self):
        self.trade()
        def good(_ticker):
            return dict(price=Decimal('123'), currency='USD', market_time=datetime.now(timezone.utc).isoformat())
        self.assertEqual(refresh(self.engine, good), 0)
        with patch('prices.yahoo_quote', side_effect=ValueError):
            def bad(_ticker):
                raise ValueError('provider unavailable')
            self.assertEqual(refresh(self.engine, bad), 1)
        state = self.state()
        self.assertEqual(state['positions'][0]['value'], 1230)
        self.assertTrue(state['positions'][0]['stale'])
        self.trade(ticker='OTHER', currency='EUR')
        refresh(self.engine, good)
        self.assertEqual(self.state()['summaries']['EUR']['missing'], 1)
        self.assertIn('Incomplete', self.get('/savings').text)

    def test_yahoo_parser_pence_conversion_and_timestamp(self):
        payload = {'chart': {'result': [{'meta': {'symbol': 'VOD.L', 'regularMarketPrice': 123.4,
                   'currency': 'GBp', 'regularMarketTime': 1735812000}}], 'error': None}}
        with patch('prices.urlopen') as request:
            request.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
            result = yahoo_quote('VOD.L')
        self.assertEqual(result['price'], Decimal('1.234'))
        self.assertEqual(result['currency'], 'GBP')

    def test_savings_mutations_require_csrf(self):
        self.assertEqual(self.post('/savings/trades', {}).status_code, 400)

    def test_pie_aggregates_stocks_and_separates_currencies(self):
        def position(ticker, currency, value, quantity=1):
            return dict(ticker=ticker, currency=currency, value=Decimal(value), quantity=quantity, name=ticker)
        positions = [position('AAPL', 'USD', '100'), position('AAPL', 'USD', '200'),
                     position('MSFT', 'USD', '100'), position('SAP.DE', 'EUR', '900'),
                     position('CLOSED', 'USD', '0', quantity=0)]
        slices = allocation(positions, 'USD')
        self.assertEqual([(s['ticker'], s['percent']) for s in slices], [('AAPL', 75), ('MSFT', 25)])
        self.assertEqual(slices[0]['value'], 300)
        self.assertTrue(all(not s['full'] for s in slices))
        self.assertTrue(all('nan' not in s['path'].lower() for s in slices))
        self.assertTrue(allocation(positions, 'EUR')[0]['full'])
        self.assertEqual(allocation(positions, 'GBP'), [])

    def test_pie_renders_hover_details_and_waits_for_missing_quotes(self):
        self.trade()
        self.assertEqual(self.state()['summaries']['USD']['allocation'], [])
        def good(_ticker):
            return dict(price=Decimal('120'), currency='USD', name='Apple Inc.',
                        market_time=datetime.now(timezone.utc).isoformat())
        refresh(self.engine, good)
        html = self.get('/savings').text
        self.assertIn('class="portfolio-pie"', html)
        self.assertIn('<circle cx="150" cy="150" r="138"', html)
        self.assertIn('Apple Inc.: $1,200.00 (100.00%)', html)
        self.assertIn('class="pie-tooltip"', html)
        self.assertIn("script-src 'none'", self.get('/savings').headers['Content-Security-Policy'])
        self.trade(ticker='MISSING')
        self.assertNotIn('class="portfolio-pie"', self.get('/savings').text)

    def test_currency_return_percentages_are_cost_weighted(self):
        self.trade(quantity='10', price='100')
        self.trade(ticker='MSFT', quantity='10', price='900')
        def good(ticker):
            return dict(price=Decimal('200' if ticker == 'AAPL' else '900'), currency='USD',
                        market_time=datetime.now(timezone.utc).isoformat())
        refresh(self.engine, good)
        total = self.state()['summaries']['USD']
        self.assertEqual(total['unrealized_percent'], 10)  # Not the unweighted 50%.
        self.assertIsNone(total['realized_percent'])
        self.trade(side='sell', quantity='5', price='120', day='2025-01-02')
        total = self.state()['summaries']['USD']
        self.assertEqual(total['realized_percent'], 20)
        self.assertEqual(total['unrealized_percent'], Decimal(500) / 9500 * 100)
        html = self.get('/savings').text
        self.assertIn('+5.26%', html)
        self.assertIn('+20.00%', html)
        self.trade(ticker='UNKNOWN', currency='USD')
        self.assertIsNone(self.state()['summaries']['USD']['unrealized_percent'])

    def test_closed_losing_position_return(self):
        self.trade()
        self.trade(side='sell', quantity='10', price='80', day='2025-01-02')
        total = self.state()['summaries']['USD']
        self.assertIsNone(total['unrealized_percent'])
        self.assertEqual(total['realized_percent'], -20)

    def test_money_preserves_precision_signs_and_currency(self):
        self.assertEqual(money(Decimal('21719.06'), 'USD'), '$21,719.06')
        self.assertEqual(money(Decimal('-21719.06'), 'EUR', signed=True), '-€21,719.06')
        self.assertEqual(money(Decimal('1234.5'), 'GBP', signed=True), '+£1,234.50')
        self.assertEqual(money(Decimal('1234.5'), 'SEK'), 'SEK 1,234.50')
        self.assertEqual(money(Decimal('999999999999999999.99'), 'USD'), '$999,999,999,999,999,999.99')
        self.assertEqual(money(Decimal('-0.001'), 'USD', signed=True), '$0.00')

    def test_dashboard_formats_prices_and_retains_escaped_stock_name(self):
        self.trade(quantity='1', price='21719.06')
        name = 'Example <Growth> & Global Holdings ' * 4
        def good(_ticker):
            return dict(price=Decimal('23000'), currency='USD', name=name,
                        market_time=datetime.now(timezone.utc).isoformat())
        refresh(self.engine, good)
        html = self.get('/savings').text
        self.assertIn('$21,719.06', html)
        self.assertIn('$23,000.0000', html)
        self.assertIn('+$1,280.94', html)
        self.assertIn('Example &lt;Growth&gt; &amp; Global Holdings', html)
        self.assertIn('class="stock-name" tabindex="0" title=', html)
        def bad(_ticker):
            raise ValueError('offline')
        refresh(self.engine, bad)
        self.assertEqual(self.state()['positions'][0]['name'], name)

    def test_yahoo_extracts_name_with_short_name_fallback(self):
        meta = dict(symbol='AAPL', regularMarketPrice=123, currency='USD',
                    regularMarketTime=1735812000, longName=' Apple   Inc. ', shortName='Apple')
        with patch('prices.urlopen') as request:
            for expected in ('Apple Inc.', 'Apple', None):
                payload = {'chart': {'result': [{'meta': meta}], 'error': None}}
                request.return_value.__enter__.return_value.read.return_value = json.dumps(payload).encode()
                self.assertEqual(yahoo_quote('AAPL')['name'], expected)
                meta.pop('longName' if expected == 'Apple Inc.' else 'shortName', None)
