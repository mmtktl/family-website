"""Decimal average-cost ledger and cached market valuations, without currency mixing."""
from collections import defaultdict
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
import re
import uuid
import math
from sqlalchemy import select
from storage import trades, quotes, instruments

ZERO = Decimal("0")


def money(value, currency, places=2, signed=False):
    """Display Decimal amounts without losing precision or mixing currencies."""
    amount = value.quantize(Decimal(1).scaleb(-places))
    sign = '-' if amount < 0 else '+' if signed and amount > 0 else ''
    prefix = {'USD': '$', 'EUR': '€', 'GBP': '£', 'JPY': '¥',
              'CAD': 'CA$', 'AUD': 'A$', 'CHF': 'CHF ', 'TRY': '₺'}.get(currency, currency + ' ')
    return f'{sign}{prefix}{abs(amount):,.{places}f}'


def positive_decimal(value):
    try:
        number = Decimal(value)
        if not number.is_finite() or not ZERO < number <= Decimal("1000000000"):
            raise ValueError()
        if number != number.quantize(Decimal("0.00000001")):
            raise ValueError()
        return number
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Quantity and price must be positive numbers, at most 1 billion, with up to 8 decimal places.") from None


def parse_trade(form):
    ticker = form.get("ticker", "").strip().upper()
    currency = form.get("currency", "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.^=-]{0,23}", ticker):
        raise ValueError("Enter a Yahoo ticker such as AAPL, VWCE.DE or BRK-B.")
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Use a three-letter currency such as EUR, USD or GBP (not pence).")
    if form.get("side") not in {"buy", "sell"}:
        raise ValueError("Choose buy or sell.")
    try:
        day = date.fromisoformat(form.get("day", ""))
    except ValueError:
        raise ValueError("Enter a valid trade date.") from None
    if day > date.today():
        raise ValueError("The trade date cannot be in the future.")
    return dict(ticker=ticker, currency=currency, side=form["side"], day=day.isoformat(),
                quantity=positive_decimal(form.get("quantity")), price=positive_decimal(form.get("price")))


def ledger(rows):
    positions = {}
    for row in sorted(rows, key=lambda r: (r["day"], r["created"], r["id"])):
        key = (row["owner"], row["ticker"], row["currency"])
        p = positions.setdefault(key, dict(owner=key[0], ticker=key[1], currency=key[2],
                                           quantity=ZERO, cost=ZERO, realized=ZERO, sold_cost=ZERO))
        qty, price = row["quantity"], row["price"]
        if row["side"] == "buy":
            p["quantity"] += qty
            p["cost"] += qty * price
        else:
            if qty > p["quantity"]:
                raise ValueError(f"This would sell more {row['ticker']} than you owned on {row['day']}.")
            basis = p["cost"] * qty / p["quantity"]
            p["realized"] += qty * price - basis
            p["sold_cost"] += basis
            p["quantity"] -= qty
            p["cost"] -= basis
            if not p["quantity"]:
                p["cost"] = ZERO
    return list(positions.values())


def allocation(positions, currency):
    """Group the selected users' open positions by stock, using market value."""
    stocks = {}
    for p in positions:
        if p['currency'] != currency or not p['quantity'] or p['value'] is None:
            continue
        stock = stocks.setdefault(p['ticker'], dict(ticker=p['ticker'], name=p['name'], value=ZERO))
        stock['value'] += p['value']
    slices = sorted(stocks.values(), key=lambda stock: (-stock['value'], stock['ticker']))
    total = sum((s['value'] for s in slices), ZERO)
    angle = -math.pi / 2
    colors = ('#183c36', '#568344', '#297d96', '#c07a31', '#895c99', '#b74f64', '#5270b1', '#727635')
    for i, stock in enumerate(slices):
        fraction = stock['value'] / total
        end = angle + float(fraction) * math.tau
        x1, y1 = 150 + 138 * math.cos(angle), 150 + 138 * math.sin(angle)
        x2, y2 = 150 + 138 * math.cos(end), 150 + 138 * math.sin(end)
        stock.update(percent=fraction * 100, color=colors[i % len(colors)], full=len(slices) == 1,
                     path=f'M 150 150 L {x1:.6f} {y1:.6f} A 138 138 0 {int(fraction > Decimal("0.5"))} 1 {x2:.6f} {y2:.6f} Z')
        angle = end
    return slices


def dashboard(db, owner):
    query = select(trades).order_by(trades.c.day, trades.c.created, trades.c.id)
    if owner != "all":
        query = query.where(trades.c.owner == owner)
    rows = [dict(r) for r in db.execute(query).mappings()]
    prices = {r["ticker"]: r for r in db.execute(select(quotes)).mappings()}
    names = dict(db.execute(select(instruments.c.ticker, instruments.c.name)).all())
    positions = ledger(rows)
    totals = defaultdict(lambda: dict(cost=ZERO, value=ZERO, realized=ZERO, unrealized=ZERO,
                                      sold_cost=ZERO, missing=0, stale=0, count=0))
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    for p in positions:
        p['name'] = names.get(p['ticker'])
        total = totals[p["currency"]]
        total["realized"] += p["realized"]
        total["sold_cost"] += p["sold_cost"]
        total["cost"] += p["cost"]
        p["average"] = p["cost"] / p["quantity"] if p["quantity"] else ZERO
        q = prices.get(p["ticker"])
        p.update(quote=q, value=None, unrealized=None, percent=None, stale=False)
        if not p["quantity"]:
            continue
        total["count"] += 1
        if not q or q["price"] is None or q["currency"] != p["currency"]:
            total["missing"] += 1
            continue
        p["value"] = p["quantity"] * q["price"]
        p["unrealized"] = p["value"] - p["cost"]
        p["percent"] = p["unrealized"] / p["cost"] * 100
        p["stale"] = bool(q["error"] or not q["checked_at"] or q["checked_at"] < cutoff)
        total["stale"] += int(p["stale"])
        total["value"] += p["value"]
        total["unrealized"] += p["unrealized"]
    for currency, total in totals.items():
        total['allocation'] = allocation(positions, currency) if not total['missing'] else []
        # Weight by invested cost, not by averaging individual stock returns.
        total['unrealized_percent'] = (total['unrealized'] / total['cost'] * 100
                                       if total['cost'] and not total['missing'] else None)
        total['realized_percent'] = (total['realized'] / total['sold_cost'] * 100
                                     if total['sold_cost'] else None)
    return dict(positions=positions, summaries=dict(totals), trades=list(reversed(rows)),
                trade_id=str(uuid.uuid4()))
