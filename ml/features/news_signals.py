"""
news_signals.py
Aggregates FE_NEWS_SENTIMENT (article-level) → FE_NEWS_SIGNALS (daily per-coin).

Read from: FE_NEWS_SENTIMENT, cc_news (both read-only)
Write to:  FE_NEWS_SIGNALS only

Usage:
    python -m ml.features.news_signals --from-date 2025-10-21
    python -m ml.features.news_signals  # reprocesses all days with new sentiment scores
"""

import argparse
import logging
import os
import statistics
from datetime import date, datetime, timedelta, timezone

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv
from crypto_db import get_db_conn


load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# Tier weights for quality-weighted sentiment
TIER_WEIGHTS = {1: 2.0, 2: 1.0, 3: 0.4}

# Tags that trigger the breaking flag
BREAKING_TAGS = {"breaking news", "breaking"}

# z-score window (days) for volume baseline
ZSCORE_WINDOW_DAYS = 30



def fetch_days_to_process(
    conn, from_date: str | None, to_date: str | None = None, rebuild_all: bool = False
) -> list[date]:
    """
    Days with scored articles, oldest first: those in the range given, every day with
    rebuild_all, else only the days that can have changed since the last run.

    An article changes its own day and the ZSCORE_WINDOW_DAYS after it, whose baselines count it.
    """
    if from_date or to_date or rebuild_all:
        query = """
            SELECT DISTINCT DATE(published_on) AS day
            FROM "FE_NEWS_SENTIMENT"
            WHERE (%(from)s::date IS NULL OR published_on >= %(from)s::date)
              AND (%(to)s::date IS NULL OR published_on < %(to)s::date + 1)
            ORDER BY day ASC
        """
        params = {"from": from_date, "to": to_date}
    else:
        query = """
            WITH last_run AS (
                SELECT LEAST(now() - interval '3 days', max(created_at) - interval '1 day') AS since
                FROM "FE_NEWS_SIGNALS" HAVING max(created_at) IS NOT NULL
            ),
            changed AS (
                SELECT DISTINCT DATE(published_on) AS day FROM "FE_NEWS_SENTIMENT"
                WHERE processed_at >= COALESCE((SELECT since FROM last_run), '-infinity')
            )
            SELECT DISTINCT DATE(s.published_on) AS day
            FROM "FE_NEWS_SENTIMENT" s
            WHERE EXISTS (SELECT 1 FROM changed c
                          WHERE DATE(s.published_on) BETWEEN c.day AND c.day + %(window)s)
            ORDER BY day ASC
        """
        params = {"window": ZSCORE_WINDOW_DAYS}
    with conn.cursor() as cur:
        cur.execute(query, params)
        return [row[0] for row in cur.fetchall()]


def fetch_daily_sentiment(conn, target_date: date) -> list[dict]:
    """
    Pull all scored articles for a given day, joined with cc_news for tags/categories.
    READ-ONLY on both tables.
    """
    day_start = datetime.combine(target_date, datetime.min.time()).replace(tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)

    query = """
        SELECT
            s.composite_score,
            s.title_score,
            s.confidence,
            s.event_type,
            s.source_tier,
            s.coins_mentioned,
            s.published_on,
            n.tags
        FROM "FE_NEWS_SENTIMENT" s
        JOIN cc_news n ON n.id = s.news_id
        WHERE s.published_on >= %(start)s
          AND s.published_on <  %(end)s
    """
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, {"start": day_start, "end": day_end})
        return cur.fetchall()


def fetch_rolling_sentiment(conn, target_date: date, days: int) -> dict[str, list[float]]:
    """
    Fetch composite scores per coin for a rolling window ending at target_date.
    Returns {slug: [score1, score2, ...]}
    READ-ONLY.
    """
    window_start = datetime.combine(target_date - timedelta(days=days), datetime.min.time()).replace(tzinfo=timezone.utc)
    window_end = datetime.combine(target_date + timedelta(days=1), datetime.min.time()).replace(tzinfo=timezone.utc)

    query = """
        SELECT s.composite_score, s.source_tier, s.coins_mentioned
        FROM "FE_NEWS_SENTIMENT" s
        WHERE s.published_on >= %(start)s
          AND s.published_on <  %(end)s
    """
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(query, {"start": window_start, "end": window_end})
        rows = cur.fetchall()

    coin_scores: dict[str, list[tuple[float, int]]] = {}
    for row in rows:
        for slug in (row["coins_mentioned"] or []):
            coin_scores.setdefault(slug, []).append(
                (row["composite_score"], row["source_tier"])
            )
    return coin_scores


NO_BASELINE = (0.0, 1.0)


def fetch_volume_baselines(conn, target_date: date) -> dict[str, tuple[float, float]]:
    """
    Return {slug: (mean, std)} of daily article counts over the past ZSCORE_WINDOW_DAYS.
    One query for every coin; a coin with no articles is absent (see NO_BASELINE). READ-ONLY.
    """
    end = datetime.combine(target_date, datetime.min.time()).replace(tzinfo=timezone.utc)
    query = """
        SELECT coin.slug, array_agg(coin.cnt) AS counts
        FROM (
            SELECT mentioned.slug, DATE(s.published_on) AS day, COUNT(*) AS cnt
            FROM "FE_NEWS_SENTIMENT" s
            CROSS JOIN LATERAL (SELECT DISTINCT unnest(s.coins_mentioned) AS slug) mentioned
            WHERE s.published_on >= %(start)s AND s.published_on < %(end)s
            GROUP BY 1, 2
        ) coin
        GROUP BY coin.slug
    """
    with conn.cursor() as cur:
        cur.execute(query, {"start": end - timedelta(days=ZSCORE_WINDOW_DAYS), "end": end})
        return {slug: volume_baseline(counts) for slug, counts in cur.fetchall()}


def volume_baseline(counts: list[int]) -> tuple[float, float]:
    std = statistics.stdev(counts) if len(counts) > 1 else 1.0
    return statistics.mean(counts), max(std, 0.01)  # avoid div-by-zero


def weighted_avg(scores_with_tiers: list[tuple[float, int]]) -> float:
    """Compute tier-weighted average sentiment."""
    if not scores_with_tiers:
        return 0.0
    total_weight = sum(TIER_WEIGHTS.get(t, 1.0) for _, t in scores_with_tiers)
    weighted_sum = sum(s * TIER_WEIGHTS.get(t, 1.0) for s, t in scores_with_tiers)
    return round(weighted_sum / total_weight, 6) if total_weight > 0 else 0.0


def build_signals_for_day(conn, target_date: date) -> list[dict]:
    """
    Build FE_NEWS_SIGNALS rows for all coins mentioned on target_date.
    """
    # Fetch 24h articles
    daily_rows = fetch_daily_sentiment(conn, target_date)
    if not daily_rows:
        log.info(f"  {target_date}: no scored articles, skipping")
        return []

    # Fetch 3d and 7d rolling windows
    rolling_3d = fetch_rolling_sentiment(conn, target_date, days=3)
    rolling_7d = fetch_rolling_sentiment(conn, target_date, days=7)
    baselines = fetch_volume_baselines(conn, target_date)

    # Aggregate 1d per coin
    coin_1d: dict[str, list[tuple[float, int]]] = {}
    coin_tags: dict[str, set[str]] = {}
    coin_events: dict[str, set[str]] = {}
    coin_tier_counts: dict[str, dict[int, int]] = {}
    coin_breaking: dict[str, bool] = {}

    # Timestamp for "past 4 hours" breaking news check
    four_hours_ago = datetime.combine(target_date + timedelta(days=1), datetime.min.time()).replace(tzinfo=timezone.utc) - timedelta(hours=4)

    for row in daily_rows:
        slugs = row["coins_mentioned"] or []
        tags_raw = (row["tags"] or "").lower()
        is_breaking = (
            any(b in tags_raw for b in BREAKING_TAGS)
            and row["published_on"] >= four_hours_ago
        )

        for slug in slugs:
            coin_1d.setdefault(slug, []).append((row["composite_score"], row["source_tier"]))
            coin_events.setdefault(slug, set()).add(row["event_type"])
            coin_tier_counts.setdefault(slug, {1: 0, 2: 0, 3: 0})
            tier = row["source_tier"] or 2
            coin_tier_counts[slug][tier] = coin_tier_counts[slug].get(tier, 0) + 1
            if is_breaking:
                coin_breaking[slug] = True

    # Handle market-proxy (bitcoin) — also collect broad-market articles
    # Articles with no specific coin but tagged CRYPTOCURRENCY/MARKET map to bitcoin via coin_mapper
    # (already handled in sentiment.py with include_market_proxy=True)

    timestamp = datetime.combine(target_date, datetime.max.time().replace(microsecond=0)).replace(tzinfo=timezone.utc)
    # Match FE_ table convention: 23:59:59 UTC
    timestamp = datetime.combine(target_date + timedelta(days=1), datetime.min.time()).replace(tzinfo=timezone.utc) - timedelta(seconds=1)

    signal_rows = []
    all_coins = set(coin_1d.keys()) | set(rolling_3d.keys()) | set(rolling_7d.keys())

    for slug in all_coins:
        scores_1d = coin_1d.get(slug, [])
        scores_3d = rolling_3d.get(slug, [])
        scores_7d = rolling_7d.get(slug, [])

        sentiment_1d = weighted_avg(scores_1d)
        sentiment_3d = weighted_avg(scores_3d)
        sentiment_7d = weighted_avg(scores_7d)
        sentiment_momentum = round(sentiment_1d - sentiment_7d, 6)

        volume_1d = len(scores_1d)
        volume_3d = len(scores_3d)

        # z-score vs 30d baseline
        mean_vol, std_vol = baselines.get(slug, NO_BASELINE)
        zscore = round((volume_1d - mean_vol) / std_vol, 4) if std_vol > 0 else 0.0

        events = coin_events.get(slug, set())
        tiers = coin_tier_counts.get(slug, {1: 0, 2: 0, 3: 0})

        signal_rows.append({
            "slug":                    slug,
            "timestamp":               timestamp,
            "news_sentiment_1d":       sentiment_1d,
            "news_sentiment_3d":       sentiment_3d,
            "news_sentiment_7d":       sentiment_7d,
            "news_sentiment_momentum": sentiment_momentum,
            "news_volume_1d":          volume_1d,
            "news_volume_3d":          volume_3d,
            "news_volume_zscore_1d":   zscore,
            "news_breaking_flag":      1 if coin_breaking.get(slug) else 0,
            "news_regulation_flag":    1 if "REGULATION" in events else 0,
            "news_security_flag":      1 if "HACK_EXPLOIT" in events else 0,
            "news_adoption_flag":      1 if "ADOPTION_PARTNERSHIP" in events else 0,
            "news_source_quality":     weighted_avg(scores_1d),  # already tier-weighted
            "news_tier1_count_1d":     tiers.get(1, 0),
            "news_tier2_count_1d":     tiers.get(2, 0),
            "news_tier3_count_1d":     tiers.get(3, 0),
            "created_at":              datetime.now(timezone.utc),
        })

    return signal_rows


def upsert_signals(conn, rows: list[dict]):
    """Write to FE_NEWS_SIGNALS. ON CONFLICT updates existing rows (re-run safe)."""
    sql = """
        INSERT INTO "FE_NEWS_SIGNALS" (
            slug, timestamp,
            news_sentiment_1d, news_sentiment_3d, news_sentiment_7d, news_sentiment_momentum,
            news_volume_1d, news_volume_3d, news_volume_zscore_1d,
            news_breaking_flag, news_regulation_flag, news_security_flag, news_adoption_flag,
            news_source_quality, news_tier1_count_1d, news_tier2_count_1d, news_tier3_count_1d,
            created_at
        ) VALUES (
            %(slug)s, %(timestamp)s,
            %(news_sentiment_1d)s, %(news_sentiment_3d)s, %(news_sentiment_7d)s, %(news_sentiment_momentum)s,
            %(news_volume_1d)s, %(news_volume_3d)s, %(news_volume_zscore_1d)s,
            %(news_breaking_flag)s, %(news_regulation_flag)s, %(news_security_flag)s, %(news_adoption_flag)s,
            %(news_source_quality)s, %(news_tier1_count_1d)s, %(news_tier2_count_1d)s, %(news_tier3_count_1d)s,
            %(created_at)s
        )
        ON CONFLICT (slug, timestamp) DO UPDATE SET
            news_sentiment_1d       = EXCLUDED.news_sentiment_1d,
            news_sentiment_3d       = EXCLUDED.news_sentiment_3d,
            news_sentiment_7d       = EXCLUDED.news_sentiment_7d,
            news_sentiment_momentum = EXCLUDED.news_sentiment_momentum,
            news_volume_1d          = EXCLUDED.news_volume_1d,
            news_volume_3d          = EXCLUDED.news_volume_3d,
            news_volume_zscore_1d   = EXCLUDED.news_volume_zscore_1d,
            news_breaking_flag      = EXCLUDED.news_breaking_flag,
            news_regulation_flag    = EXCLUDED.news_regulation_flag,
            news_security_flag      = EXCLUDED.news_security_flag,
            news_adoption_flag      = EXCLUDED.news_adoption_flag,
            news_source_quality     = EXCLUDED.news_source_quality,
            news_tier1_count_1d     = EXCLUDED.news_tier1_count_1d,
            news_tier2_count_1d     = EXCLUDED.news_tier2_count_1d,
            news_tier3_count_1d     = EXCLUDED.news_tier3_count_1d,
            created_at              = EXCLUDED.created_at
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_batch(cur, sql, rows, page_size=500)
    conn.commit()


def run(from_date: str | None = None, to_date: str | None = None, rebuild_all: bool = False):
    conn = get_db_conn()

    days = fetch_days_to_process(conn, from_date, to_date, rebuild_all)
    log.info(f"Days to process: {len(days)} (from {days[0] if days else 'none'} to {days[-1] if days else 'none'})")

    total_rows = 0
    for i, day in enumerate(days):
        log.info(f"[{i+1}/{len(days)}] Building signals for {day}")
        rows = build_signals_for_day(conn, day)
        if rows:
            upsert_signals(conn, rows)
            total_rows += len(rows)
            log.info(f"  → {len(rows)} coin-day rows upserted")

    conn.close()
    log.info(f"Complete. Total rows written to FE_NEWS_SIGNALS: {total_rows}")
    return total_rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aggregate sentiment → FE_NEWS_SIGNALS")
    parser.add_argument("--all", action="store_true",
                        help="Rebuild every day (default: only days changed since the last run)")
    parser.add_argument("--from-date", type=str, default=None,
                        help="Start date YYYY-MM-DD")
    parser.add_argument("--to-date", type=str, default=None,
                        help="End date YYYY-MM-DD inclusive (default: today)")
    args = parser.parse_args()
    run(from_date=args.from_date, to_date=args.to_date, rebuild_all=args.all)
