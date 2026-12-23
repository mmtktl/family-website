"""Shared PostgreSQL schema. SQLite is supported only for local tests/development."""
from sqlalchemy import (create_engine, MetaData, Table, Column, String, Integer,
                        Numeric, ForeignKey, CheckConstraint, insert, select, Text)

USERS = ("mmtktl", "selisko")
metadata = MetaData()
accounts = Table("account", metadata, Column("username", String(32), primary_key=True))
completion = Table("completion", metadata, Column("day", String(10), primary_key=True),
                   Column("task", String(40), primary_key=True))
trades = Table("trade", metadata,
    Column("id", String(36), primary_key=True),
    Column("owner", ForeignKey("account.username"), nullable=False),
    Column("ticker", String(24), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("side", String(4), nullable=False),
    Column("quantity", Numeric(24, 8), nullable=False),
    Column("price", Numeric(24, 8), nullable=False),
    Column("day", String(10), nullable=False),
    Column("created", String(32), nullable=False),
    Column("revision", Integer, nullable=False, default=1),
    CheckConstraint("quantity > 0 AND price > 0"),
    CheckConstraint("side IN ('buy', 'sell')"))
quotes = Table("quote", metadata,
    Column("ticker", String(24), primary_key=True),
    Column("currency", String(3)), Column("price", Numeric(24, 8)),
    Column("market_time", String(32)), Column("checked_at", String(32)),
    Column("attempted_at", String(32)), Column("error", String(160)))
instruments = Table("instrument", metadata,
    Column("ticker", String(24), primary_key=True),
    Column("name", String(256), nullable=False))
football_cache = Table('football_cache', metadata,
    Column('league', String(32), primary_key=True), Column('payload', Text),
    Column('checked_at', String(32)), Column('attempted_at', String(32)),
    Column('error', String(160)))
football_refresh = Table('football_refresh', metadata,
    Column('id', Integer, primary_key=True), Column('state', String(16), nullable=False),
    Column('requested_at', String(32)), Column('requested_by', String(32)),
    Column('finished_at', String(32)))
shopping_list = Table('shopping_list', metadata,
    Column('id', Integer, primary_key=True),
    Column('markdown', Text, nullable=False, default=''),
    Column('revision', Integer, nullable=False, default=1))


def make_engine(url):
    kwargs = {"pool_pre_ping": True}
    if url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("sqlite:"):
        kwargs["connect_args"] = {"timeout": 15}
    return create_engine(url, **kwargs)


def initialize(engine):
    # Additive first schema only; future schema changes need versioned migrations.
    metadata.create_all(engine)
    with engine.begin() as db:
        if not db.execute(select(shopping_list.c.id).where(shopping_list.c.id == 1)).first():
            db.execute(insert(shopping_list).values(id=1, markdown='', revision=1))
        if not db.execute(select(football_refresh.c.id).where(football_refresh.c.id == 1)).first():
            db.execute(insert(football_refresh).values(id=1, state='idle'))
        existing = set(db.execute(select(accounts.c.username)).scalars())
        for user in USERS:
            if user not in existing:
                db.execute(insert(accounts).values(username=user))


def lock_account(db, owner):
    # Serializes writes per owner so two simultaneous sells cannot oversell.
    if db.dialect.name == "sqlite":
        db.exec_driver_sql("BEGIN IMMEDIATE")
    else:
        db.execute(select(accounts.c.username).where(accounts.c.username == owner).with_for_update()).one()
