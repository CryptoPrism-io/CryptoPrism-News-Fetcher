"""Which days the nightly news job rebuilds. Needs a throwaway Postgres at TEST_DATABASE_URL."""

import os
from datetime import date, datetime, timedelta, timezone

import psycopg2
import pytest

from ml.features.news_signals import fetch_days_to_process

URL = os.environ.get("TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    "localhost" not in URL and "127.0.0.1" not in URL, reason="no local TEST_DATABASE_URL"
)
TODAY = datetime.now(timezone.utc).replace(hour=1, minute=0, second=0, microsecond=0)


@pytest.fixture
def conn():
    con = psycopg2.connect(URL, options="-c timezone=UTC")
    with con.cursor() as cur:
        cur.execute('CREATE TEMP TABLE "FE_NEWS_SENTIMENT" (published_on timestamptz, processed_at timestamptz)')
        cur.execute('CREATE TEMP TABLE "FE_NEWS_SIGNALS" (created_at timestamptz)')
        for ago in range(100):  # one article a day, scored the day after
            day = TODAY - timedelta(days=ago)
            cur.execute('INSERT INTO "FE_NEWS_SENTIMENT" VALUES (%s, %s)', (day, day + timedelta(days=1)))
    yield con
    con.close()


def days_ago(ago: int) -> date:
    return (TODAY - timedelta(days=ago)).date()


def ran(conn, ago: int):
    with conn.cursor() as cur:
        cur.execute('INSERT INTO "FE_NEWS_SIGNALS" VALUES (%s)', (TODAY - timedelta(days=ago),))


def test_a_first_run_builds_every_day(conn):
    assert len(fetch_days_to_process(conn, None)) == 100


def test_a_nightly_run_builds_only_recent_days(conn):
    ran(conn, 1)
    days = fetch_days_to_process(conn, None)
    assert days[-1] == days_ago(0) and 3 <= len(days) <= 6


def test_an_outage_is_caught_up(conn):
    ran(conn, 10)
    assert fetch_days_to_process(conn, None)[0] <= days_ago(10)


def test_an_old_article_scored_late_rebuilds_the_30_days_it_counts_in(conn):
    ran(conn, 1)
    with conn.cursor() as cur:
        cur.execute('INSERT INTO "FE_NEWS_SENTIMENT" VALUES (%s, %s)', (TODAY - timedelta(days=80), TODAY))
    days = fetch_days_to_process(conn, None)
    assert {days_ago(80), days_ago(50)} <= set(days) and days_ago(49) not in days and days_ago(81) not in days


def test_a_range_includes_its_last_day_and_all_means_all(conn):
    ran(conn, 1)
    assert fetch_days_to_process(conn, str(days_ago(6)), str(days_ago(5))) == [days_ago(6), days_ago(5)]
    assert len(fetch_days_to_process(conn, None, rebuild_all=True)) == 100
