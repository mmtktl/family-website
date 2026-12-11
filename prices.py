"""Best-effort Yahoo chart quotes. No network request happens in a web request."""
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import json
import re
from urllib.parse import quote
from urllib.request import Request, urlopen
from sqlalchemy import select, insert, update, text
from storage import trades, quotes, instruments


def yahoo_quote(ticker):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(ticker, safe='')}?interval=1d&range=5d"
    req = Request(url, headers={"User-Agent": "family-savings/1.0", "Accept": "application/json"})
    with urlopen(req, timeout=15) as response:
        payload = response.read(2_000_001)
    if len(payload) > 2_000_000:
        raise ValueError("Oversized quote response")
    chart = json.loads(payload)["chart"]
    if chart.get("error"):
        raise ValueError("Quote unavailable")
    meta = chart["result"][0]["meta"]
    if meta.get("symbol", "").upper() != ticker:
        raise ValueError("Unexpected symbol")
    price = Decimal(str(meta["regularMarketPrice"]))
    currency = meta["currency"]
    if currency in {"GBp", "GBX"}:
        currency, price = "GBP", price / 100
    if not re.fullmatch(r"[A-Z]{3}", currency) or not price.is_finite() or not 0 < price <= 10**12:
        raise ValueError("Unsupported quote units or price")
    market = datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc)
    if market > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise ValueError("Invalid market timestamp")
    name = meta.get('longName') or meta.get('shortName')
    name = ' '.join(name.split())[:256] if isinstance(name, str) else None
    return dict(price=price, currency=currency, market_time=market.isoformat(), name=name)


def refresh(engine, fetch=yahoo_quote):
    failures = 0
    # Session-level advisory lock spans independent per-symbol commits.
    with engine.connect() as lock:
        if engine.dialect.name == "postgresql":
            acquired = lock.execute(text("SELECT pg_try_advisory_lock(72841951)")).scalar()
            lock.commit()
            if not acquired:
                return 0
        try:
            with engine.connect() as db:
                symbols = db.execute(select(trades.c.ticker).distinct()).scalars().all()
            for ticker in symbols:
                now = datetime.now(timezone.utc).isoformat()
                name = None
                try:
                    values = dict(fetch(ticker), checked_at=now, attempted_at=now, error=None)
                    name = values.pop('name', None)
                except Exception:
                    # Do not log response bodies or credentials; retain the previous good quote.
                    failures += 1
                    values = dict(attempted_at=now, error="Refresh failed; last successful price retained.")
                with engine.begin() as db:
                    if name:
                        if db.execute(select(instruments.c.ticker).where(instruments.c.ticker == ticker)).first():
                            db.execute(update(instruments).where(instruments.c.ticker == ticker).values(name=name))
                        else:
                            db.execute(insert(instruments).values(ticker=ticker, name=name))
                    if db.execute(select(quotes.c.ticker).where(quotes.c.ticker == ticker)).first():
                        db.execute(update(quotes).where(quotes.c.ticker == ticker).values(**values))
                    else:
                        db.execute(insert(quotes).values(ticker=ticker, **values))
        finally:
            if engine.dialect.name == "postgresql":
                lock.execute(text("SELECT pg_advisory_unlock(72841951)"))
                lock.commit()
    return failures
