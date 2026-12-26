"""daily_signals reads one day of the five cp_backtest tables, joined by slug.

Needs a throwaway Postgres: TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres
"""
import os

import pytest

psycopg2 = pytest.importorskip("psycopg2")
pytest.importorskip("pandas")
URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="needs TEST_DATABASE_URL")

COLUMNS = {
    "FE_PCT_CHANGE": ["m_pct_1d", "d_pct_cum_ret", "d_pct_var", "d_pct_cvar", "d_pct_vol_1d"],
    "FE_MOMENTUM_SIGNALS": ["m_mom_roc_bin", "m_mom_williams_%_bin", "m_mom_smi_bin",
                            "m_mom_cmo_bin", "m_mom_mom_bin"],
    "FE_OSCILLATORS_SIGNALS": ["m_osc_macd_crossover_bin", "m_osc_cci_bin", "m_osc_adx_bin",
                               "m_osc_uo_bin", "m_osc_ao_bin", "m_osc_trix_bin"],
    "FE_TVV_SIGNALS": ["m_tvv_obv_1d_binary", "d_tvv_sma9_18", "d_tvv_ema9_18",
                       "d_tvv_sma21_108", "d_tvv_ema21_108", "m_tvv_cmf"],
    "FE_RATIOS_SIGNALS": ["m_rat_alpha_bin", "d_rat_beta_bin", "v_rat_sharpe_bin",
                          "v_rat_sortino_bin", "v_rat_teynor_bin", "v_rat_common_sense_bin",
                          "v_rat_information_bin", "v_rat_win_loss_bin", "m_rat_win_rate_bin",
                          "m_rat_ror_bin", "d_rat_pain_bin"],
}


def _connect(tz):
    conn = psycopg2.connect(URL)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f"SET TimeZone = '{tz}'")
    return conn


def _seed():
    with _connect("UTC") as conn, conn.cursor() as cur:
        for table, cols in COLUMNS.items():
            cur.execute(f'DROP TABLE IF EXISTS "{table}"')
            defs = ", ".join(f'"{c}" double precision' for c in cols)
            cur.execute(f'CREATE TABLE "{table}" (slug text, "timestamp" timestamptz, {defs})')

        def put(table, slug, ts, value):
            cols = COLUMNS[table]
            names = ", ".join(f'"{c}"' for c in cols).replace("%", "%%")
            marks = ", ".join(["%s"] * len(cols))
            cur.execute(
                f'INSERT INTO "{table}" (slug, "timestamp", {names}) VALUES (%s, %s, {marks})',
                [slug, ts] + [value] * len(cols),
            )

        for day, value in (("2026-12-23", 1.0), ("2026-12-24", 2.0), ("2026-12-25", 3.0)):
            for table in COLUMNS:
                put(table, "bitcoin", f"{day} 23:59:59+00", value)
        put("FE_PCT_CHANGE", "solana", "2026-12-24 00:00:00+00", 4.0)  # first second of the day
        put("FE_MOMENTUM_SIGNALS", "solana", "2026-12-25 00:00:00+00", 5.0)  # next day: no match


def test_reads_one_day_and_joins_each_table_by_slug(monkeypatch):
    import crypto_db

    from ml.inference import daily_signals

    _seed()
    monkeypatch.setenv("DB_BACKTEST_NAME", "cp_backtest")
    monkeypatch.setattr(crypto_db, "get_backtest_conn", lambda: _connect("UTC"))
    features = [c for cols in COLUMNS.values() for c in cols]

    rows = daily_signals.fetch_today_features(_connect("UTC"), features, "2026-12-24")

    assert [r["slug"] for r in rows] == ["bitcoin", "solana"]
    assert {rows[0][f] for f in features} == {2.0}
    assert rows[1]["m_pct_1d"] == 4.0
    assert all(rows[1][f] != rows[1][f] for f in COLUMNS["FE_MOMENTUM_SIGNALS"])  # NaN


def test_the_day_follows_the_session_time_zone_like_date_did(monkeypatch):
    import crypto_db

    from ml.inference import daily_signals

    _seed()
    monkeypatch.setenv("DB_BACKTEST_NAME", "cp_backtest")
    # 2026-12-24 23:59:59 UTC is already the 25th in Kolkata; DATE() said so too.
    monkeypatch.setattr(crypto_db, "get_backtest_conn", lambda: _connect("Asia/Kolkata"))

    rows = daily_signals.fetch_today_features(_connect("UTC"), ["m_pct_1d"], "2026-12-25")

    assert [(r["slug"], r["m_pct_1d"]) for r in rows] == [("bitcoin", 2.0)]
