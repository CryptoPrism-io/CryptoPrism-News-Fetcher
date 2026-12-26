"""The cc_news writers count new rows with RETURNING, not a COUNT(*) of the whole table.

Needs a throwaway Postgres: TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres
"""
import logging
import os
from datetime import datetime, timezone

import pytest

psycopg2 = pytest.importorskip("psycopg2")
URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="needs TEST_DATABASE_URL")


class _Statements(logging.Handler):
    def __init__(self):
        super().__init__()
        self.sql = []

    def emit(self, record):
        self.sql.append(str(record.msg))


def _connect(seen):
    """A connection that records every statement it sends."""
    from psycopg2.extras import LoggingConnection

    conn = psycopg2.connect(URL, connection_factory=LoggingConnection)
    log = logging.getLogger("test_news_insert_counts")
    log.addHandler(seen)
    log.setLevel(logging.DEBUG)
    conn.initialize(log)
    return conn


def _article(i):
    return {
        "id": i, "title": f"Story {i}", "published_on": 1766000000 + i, "source": "coindesk",
        "source_info": {"name": "CoinDesk"}, "url": f"https://news.example/{i}",
        "categories": "BTC|MARKET", "tags": "", "lang": "EN", "body": "text", "imageurl": "",
        "upvotes": 0, "downvotes": 0,
    }


def _row(i):
    return {
        "id": i, "title": f"Story {i}", "published_on": datetime(2026, 12, 25, tzinfo=timezone.utc),
        "source": "cv", "source_name": "CV", "url": f"https://cv.example/{i}", "categories": "BTC",
        "tags": "", "lang": "EN", "body": "text", "body_length": 4, "has_image": False,
        "imageurl": "", "upvotes": 0, "downvotes": 0,
        "fetched_at": datetime(2026, 12, 25, tzinfo=timezone.utc),
    }


def test_insert_articles_counts_only_new_rows(monkeypatch):
    from etl.load import db_cc_news

    seen = _Statements()
    monkeypatch.setattr(db_cc_news, "get_db_connection", lambda: _connect(seen))
    with psycopg2.connect(URL) as conn, conn.cursor() as cur:
        cur.execute("DROP TABLE IF EXISTS cc_news")
    db_cc_news.create_cc_news_table()

    first = db_cc_news.insert_articles([_article(1), _article(2)])
    again = db_cc_news.insert_articles([_article(1), _article(2), _article(3)])

    assert first == {"inserted": 2, "duplicates": 0, "errors": 0}
    assert again == {"inserted": 1, "duplicates": 2, "errors": 0}
    assert not [q for q in seen.sql if "COUNT(" in q.upper()]


def test_insert_db_counts_only_new_rows():
    from etl.extract.fetch_ccv import insert_db

    table = "cc_news_test_insert_counts"
    with psycopg2.connect(URL) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE IF EXISTS {table}")

    seen = _Statements()
    conn = _connect(seen)
    try:
        assert insert_db([_row(1), _row(2)], table, conn=conn) == 2
        assert insert_db([_row(2), _row(3), _row(4)], table, conn=conn) == 2
        assert insert_db([_row(4)], table, create_table=False, conn=conn) == 0
    finally:
        conn.close()
    assert not [q for q in seen.sql if "COUNT(" in q.upper()]
