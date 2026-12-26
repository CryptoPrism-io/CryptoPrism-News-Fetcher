"""
daily_signals.py
Loads active model from ML_MODEL_REGISTRY, runs inference on today's features,
writes results to ML_SIGNALS. Plugs into etl_runs via etl_tracker.

Usage:
    python -m ml.inference.daily_signals
    python -m ml.inference.daily_signals --date 2026-02-24
"""

import argparse
import json
import logging
import os
import pickle
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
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

ZSCORE_WINDOW = 30   # rolling lookback in days
ZSCORE_BUY    = 1.5  # z > this → BUY
ZSCORE_SELL   = -1.5 # z < this → SELL
ZSCORE_MIN_OBS = 10  # minimum history to compute z-score



def load_model_artifact(artifact_path: str) -> dict:
    path = Path(artifact_path.replace("\\", "/"))
    if not path.exists():
        raise FileNotFoundError(f"Model artifact not found: {artifact_path}")
    with open(path, "rb") as f:
        return pickle.load(f)


def resolve_inference_features(active: dict, artifact: dict) -> list[str]:
    """Decide which feature columns to build the inference matrix X from.

    Source of truth is the *loaded model artifact's own feature list*
    (``artifact["features"]``), NOT the registry's ``features_used``. The
    pickled ``{model, features}`` pair is internally consistent — the model was
    fit on exactly those columns — whereas ``ML_MODEL_REGISTRY.features_used``
    can drift from the .pkl actually present at ``artifact_path`` (the artifact
    filename is shared across model ids and shuttled through run-scoped GitHub
    caches). Trusting the registry is what produced the production crash
    "X has 113 features, but LGBMClassifier is expecting 95 features as input".

    Aligning to the artifact makes inference robust to that drift and matches
    the behaviour already used by ``hourly_signals.py``. Registry/artifact
    disagreement is logged loudly so ops can spot a stale active artifact.
    """
    features = artifact.get("features")
    if not features:
        # Older artifacts may not embed a feature list — fall back to the
        # model's own recorded feature names.
        model = artifact.get("model")
        features = list(getattr(model, "feature_name_", []) or [])

    registry_raw = active.get("features_used")
    registry_features = (
        json.loads(registry_raw) if isinstance(registry_raw, str) else registry_raw
    )

    if not features:
        # Nothing usable on the artifact — last resort is the registry list.
        log.warning(
            "Model artifact has no feature list; falling back to registry "
            "features_used for model_id=%s.", active.get("model_id"),
        )
        return list(registry_features or [])

    if registry_features is not None and len(registry_features) != len(features):
        log.warning(
            "Registry features_used (%d) != model artifact features (%d) for "
            "model_id=%s. Using the artifact's feature contract. The active "
            "registry row may reference a stale/mismatched pickle at %s — "
            "verify/retrain the active model artifact.",
            len(registry_features), len(features), active.get("model_id"),
            active.get("artifact_path"),
        )

    return list(features)


def fetch_today_features(conn, features: list[str], target_date: str) -> list[dict]:
    """
    Build feature matrix by querying cp_backtest for price features
    (full history) and dbcp for supplementary features (DMV, fear-greed, news).
    Falls back to the inference MV on dbcp if DB_BACKTEST_NAME is not set.
    """
    import pandas as pd
    from crypto_db import get_backtest_conn

    backtest_name = os.environ.get("DB_BACKTEST_NAME", "").strip()
    if not backtest_name:
        # Fallback: original MV-based approach
        col_sql = ", ".join(f'"{c}"' for c in ["slug", "timestamp"] + features).replace("%", "%%")
        query = f"""
            SELECT {col_sql}
            FROM "mv_ml_inference_matrix"
            WHERE timestamp >= %(day)s::date AND timestamp < %(day)s::date + 1
            ORDER BY slug
        """
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(query, {"day": target_date})
            return cur.fetchall()

    # --- Dual-DB approach: price features from cp_backtest ---
    bt_conn = get_backtest_conn()
    # Each table gets the day as a range: DATE("timestamp") = ... cannot use its index.
    price_sql = """
        SELECT pct.slug, pct."timestamp",
               pct.m_pct_1d, pct.d_pct_cum_ret, pct.d_pct_var,
               pct.d_pct_cvar, pct.d_pct_vol_1d,
               mom.m_mom_roc_bin, mom."m_mom_williams_%%_bin",
               mom.m_mom_smi_bin, mom.m_mom_cmo_bin, mom.m_mom_mom_bin,
               osc.m_osc_macd_crossover_bin, osc.m_osc_cci_bin,
               osc.m_osc_adx_bin, osc.m_osc_uo_bin, osc.m_osc_ao_bin,
               osc.m_osc_trix_bin,
               tvv.m_tvv_obv_1d_binary, tvv.d_tvv_sma9_18,
               tvv.d_tvv_ema9_18, tvv.d_tvv_sma21_108,
               tvv.d_tvv_ema21_108, tvv.m_tvv_cmf,
               rat.m_rat_alpha_bin, rat.d_rat_beta_bin,
               rat.v_rat_sharpe_bin, rat.v_rat_sortino_bin,
               rat.v_rat_teynor_bin, rat.v_rat_common_sense_bin,
               rat.v_rat_information_bin, rat.v_rat_win_loss_bin,
               rat.m_rat_win_rate_bin, rat.m_rat_ror_bin, rat.d_rat_pain_bin
        FROM "FE_PCT_CHANGE" pct
        LEFT JOIN "FE_MOMENTUM_SIGNALS" mom
            ON mom.slug = pct.slug AND DATE(mom."timestamp") = DATE(pct."timestamp")
            AND mom."timestamp" >= %(day)s::date AND mom."timestamp" < %(day)s::date + 1
        LEFT JOIN "FE_OSCILLATORS_SIGNALS" osc
            ON osc.slug = pct.slug AND DATE(osc."timestamp") = DATE(pct."timestamp")
            AND osc."timestamp" >= %(day)s::date AND osc."timestamp" < %(day)s::date + 1
        LEFT JOIN "FE_TVV_SIGNALS" tvv
            ON tvv.slug = pct.slug AND DATE(tvv."timestamp") = DATE(pct."timestamp")
            AND tvv."timestamp" >= %(day)s::date AND tvv."timestamp" < %(day)s::date + 1
        LEFT JOIN "FE_RATIOS_SIGNALS" rat
            ON rat.slug = pct.slug AND DATE(rat."timestamp") = DATE(pct."timestamp")
            AND rat."timestamp" >= %(day)s::date AND rat."timestamp" < %(day)s::date + 1
        WHERE pct."timestamp" >= %(day)s::date AND pct."timestamp" < %(day)s::date + 1
        ORDER BY pct.slug
    """
    df = pd.read_sql(price_sql, bt_conn, params={"day": target_date})
    bt_conn.close()

    if df.empty:
        return []

    log.info(f"Fetched {len(df)} price-feature rows from cp_backtest")

    # --- Supplementary features from dbcp ---

    # Fear & Greed index (one value per date, no slug)
    try:
        df_fg = pd.read_sql(
            'SELECT fear_greed_index FROM "FE_FEAR_GREED_CMC" '
            'WHERE DATE("timestamp") = %s LIMIT 1',
            conn, params=(target_date,),
        )
        df["fear_greed_index"] = (
            float(df_fg["fear_greed_index"].iloc[0]) if not df_fg.empty else np.nan
        )
    except Exception:
        df["fear_greed_index"] = np.nan

    # News signals
    news_cols = [
        "news_sentiment_1d", "news_sentiment_3d", "news_sentiment_7d",
        "news_sentiment_momentum", "news_volume_1d", "news_volume_zscore_1d",
        "news_breaking_flag", "news_regulation_flag", "news_security_flag",
        "news_adoption_flag", "news_source_quality", "news_tier1_count_1d",
    ]
    try:
        cols_sql = ", ".join(news_cols)
        df_news = pd.read_sql(
            f'SELECT slug, {cols_sql} FROM "FE_NEWS_SIGNALS" '
            f'WHERE "timestamp" >= %(day)s::date AND "timestamp" < %(day)s::date + 1',
            conn, params={"day": target_date},
        )
        if not df_news.empty:
            df = df.merge(df_news, on="slug", how="left")
        else:
            for c in news_cols:
                df[c] = np.nan
    except Exception:
        for c in news_cols:
            df[c] = np.nan

    # Ensure all requested features exist (fill missing with NaN)
    missing = [f for f in features if f not in df.columns]
    if missing:
        log.warning(f"Missing features (will be NaN): {missing}")
        for f in missing:
            df[f] = np.nan

    return df[["slug", "timestamp"] + features].to_dict("records")


def get_shap_top5(model, X: np.ndarray, features: list[str]) -> list[dict]:
    """Compute SHAP values and return top-5 features driving the BUY signal."""
    try:
        import shap
        explainer = shap.TreeExplainer(model)
        sv = explainer.shap_values(X)   # (3, N, F)
        # BUY class = index 2; take mean abs per feature
        importance = sv[2].flatten() if X.shape[0] == 1 else sv[2].mean(axis=0)
        ranked = sorted(
            zip(features, importance.tolist()),
            key=lambda x: abs(x[1]),
            reverse=True,
        )[:5]
        return [{"feature": f, "shap": round(v, 5)} for f, v in ranked]
    except Exception:
        return []


def fetch_historical_scores(conn, slugs: list[str], before_date: str, model_id: int) -> dict:
    """Fetch last ZSCORE_WINDOW days of signal_score per coin for z-score computation."""
    query = """
        SELECT slug, signal_score
        FROM "ML_SIGNALS"
        WHERE slug = ANY(%s)
          AND feature_date < %s
          AND model_id = %s
        ORDER BY slug, feature_date DESC
    """
    with conn.cursor() as cur:
        cur.execute(query, (slugs, before_date, model_id))
        rows = cur.fetchall()

    # Group by slug, keep only last ZSCORE_WINDOW scores
    from collections import defaultdict
    history = defaultdict(list)
    for slug, score in rows:
        if len(history[slug]) < ZSCORE_WINDOW:
            history[slug].append(score)
    return dict(history)


def compute_zscores(signal_rows: list[dict], history: dict) -> list[dict]:
    """Add zscore_30d and direction_zscore to each signal row."""
    for row in signal_rows:
        slug = row["slug"]
        hist = history.get(slug, [])
        if len(hist) >= ZSCORE_MIN_OBS:
            mean = np.mean(hist)
            std = np.std(hist, ddof=1)
            if std > 0:
                z = (row["signal_score"] - mean) / std
                row["zscore_30d"] = round(float(z), 6)
                if z > ZSCORE_BUY:
                    row["direction_zscore"] = 1
                elif z < ZSCORE_SELL:
                    row["direction_zscore"] = -1
                else:
                    row["direction_zscore"] = 0
            else:
                row["zscore_30d"] = None
                row["direction_zscore"] = None
        else:
            row["zscore_30d"] = None
            row["direction_zscore"] = None
    return signal_rows


def write_signals(conn, rows: list[dict]):
    sql = """
        INSERT INTO "ML_SIGNALS" (
            slug, timestamp, signal_score, direction,
            prob_buy, prob_hold, prob_sell, confidence,
            top_features, model_id, feature_date, created_at,
            zscore_30d, direction_zscore
        ) VALUES (
            %(slug)s, %(timestamp)s, %(signal_score)s, %(direction)s,
            %(prob_buy)s, %(prob_hold)s, %(prob_sell)s, %(confidence)s,
            %(top_features)s, %(model_id)s, %(feature_date)s, %(created_at)s,
            %(zscore_30d)s, %(direction_zscore)s
        )
        ON CONFLICT (slug, timestamp, model_id) DO UPDATE SET
            signal_score     = EXCLUDED.signal_score,
            direction        = EXCLUDED.direction,
            prob_buy         = EXCLUDED.prob_buy,
            prob_hold        = EXCLUDED.prob_hold,
            prob_sell         = EXCLUDED.prob_sell,
            confidence       = EXCLUDED.confidence,
            top_features     = EXCLUDED.top_features,
            created_at       = EXCLUDED.created_at,
            zscore_30d       = EXCLUDED.zscore_30d,
            direction_zscore = EXCLUDED.direction_zscore
    """
    with conn.cursor() as cur:
        psycopg2.extras.execute_batch(cur, sql, rows, page_size=500)
    conn.commit()


def run(target_date: str | None = None):
    from ml.models.registry import get_active_model
    from ml.inference.etl_tracker import track

    if not target_date:
        target_date = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")

    log.info(f"Running daily signals for {target_date}")

    with track("ml_daily_signals") as t:
        conn = get_db_conn()

        # Get active model
        active = get_active_model(conn)
        if not active:
            log.error("No active model in ML_MODEL_REGISTRY. Train a model first.")
            conn.close()
            return 0

        model_id = active["model_id"]
        artifact_path = active["artifact_path"]

        log.info(f"Active model: {active['model_name']} (id={model_id})")

        # Load artifact
        artifact = load_model_artifact(artifact_path)
        model       = artifact["model"]
        label_remap = artifact["label_remap"]   # {0: -1, 1: 0, 2: 1}

        # Build X from the model's OWN feature contract (the artifact), not the
        # registry's features_used — the two can drift (see
        # resolve_inference_features) and trusting the registry crashes
        # predict_proba. Matches hourly_signals.py.
        features = resolve_inference_features(active, artifact)

        # Fetch features
        rows = fetch_today_features(conn, features, target_date)
        if not rows:
            log.warning(f"No feature rows found for {target_date}. Skipping.")
            conn.close()
            return 0

        # Universe filter: only predict for coins the model was trained on
        from ml.models.train_lgbm import get_top_universe_slugs
        from crypto_db import get_backtest_conn
        try:
            bt = get_backtest_conn()
            top_slugs = set(get_top_universe_slugs(bt))
            bt.close()
            before_n = len(rows)
            rows = [r for r in rows if r["slug"] in top_slugs]
            log.info(f"Universe filter: {before_n} → {len(rows)} coins")
        except Exception as e:
            log.warning(f"Universe filter skipped: {e}")

        if not rows:
            log.warning("No coins after universe filter. Skipping.")
            conn.close()
            return 0

        log.info(f"Running inference on {len(rows)} coins")

        # Build X matrix
        import pandas as pd
        df = pd.DataFrame(rows)
        X = df[features].values.astype(np.float32)

        # Predict
        probs = model.predict_proba(X)            # shape (N, 3): [P(sell), P(hold), P(buy)]
        pred_class = np.argmax(probs, axis=1)
        directions = np.array([label_remap[c] for c in pred_class])
        signal_scores = probs[:, 2] - probs[:, 0]  # P(buy) - P(sell)

        # Regime gating: adjust signal scores based on current market regime
        from ml.models.regime import MissingRegime, get_regime_for
        try:
            from ml.models.train_ensemble import apply_regime_gating
            regime, regime_conf = get_regime_for(conn, target_date)
            for i in range(len(signal_scores)):
                signal_scores[i] = apply_regime_gating(float(signal_scores[i]), regime, regime_conf)
            log.info(f"Regime gating applied: {regime} (confidence={regime_conf:.2f})")
        except MissingRegime:
            raise
        except Exception as e:
            log.warning(f"Regime gating skipped: {e}")

        # SHAP for a sample (top-20 by signal score)
        top20_idx = np.argsort(signal_scores)[-20:]

        signal_rows = []
        now = datetime.now(timezone.utc)
        # Daily timestamp at 23:59:59 UTC matching FE_ convention
        ts = datetime.strptime(f"{target_date} 23:59:59", "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)

        for i, row in enumerate(rows):
            prob_sell, prob_hold, prob_buy = float(probs[i, 0]), float(probs[i, 1]), float(probs[i, 2])
            shap_feats = []
            if i in top20_idx:
                shap_feats = get_shap_top5(model, X[i:i+1], features)

            signal_rows.append({
                "slug":         row["slug"],
                "timestamp":    ts,
                "signal_score": round(float(signal_scores[i]), 6),
                "direction":    int(directions[i]),
                "prob_buy":     round(prob_buy, 6),
                "prob_hold":    round(prob_hold, 6),
                "prob_sell":    round(prob_sell, 6),
                "confidence":   round(max(prob_buy, prob_hold, prob_sell), 6),
                "top_features": json.dumps(shap_feats) if shap_feats else None,
                "model_id":     model_id,
                "feature_date": target_date,
                "created_at":   now,
            })

        # Compute rolling z-scores
        slugs = [r["slug"] for r in signal_rows]
        history = fetch_historical_scores(conn, slugs, target_date, model_id)
        signal_rows = compute_zscores(signal_rows, history)

        n_with_z = sum(1 for r in signal_rows if r["zscore_30d"] is not None)
        log.info(f"Z-scores computed for {n_with_z}/{len(signal_rows)} coins (need {ZSCORE_MIN_OBS}+ days history)")

        write_signals(conn, signal_rows)
        conn.close()

        t.rows = len(signal_rows)
        log.info(f"Written {len(signal_rows)} signals to ML_SIGNALS for {target_date}")

        # Log z-score BUY/SELL signals
        z_buys = sorted(
            [r for r in signal_rows if r.get("direction_zscore") == 1],
            key=lambda x: -(x["zscore_30d"] or 0)
        )
        z_sells = sorted(
            [r for r in signal_rows if r.get("direction_zscore") == -1],
            key=lambda x: (x["zscore_30d"] or 0)
        )
        log.info(f"Z-score signals: {len(z_buys)} BUY, {len(z_sells)} SELL, "
                 f"{len(signal_rows) - len(z_buys) - len(z_sells)} HOLD")

        if z_buys:
            log.info(f"Top-10 BUY (z > {ZSCORE_BUY}):")
            for b in z_buys[:10]:
                log.info(f"  {b['slug']:20s}  z={b['zscore_30d']:+.3f}  score={b['signal_score']:+.4f}")

        if z_sells:
            log.info(f"Top-10 SELL (z < {ZSCORE_SELL}):")
            for s in z_sells[:10]:
                log.info(f"  {s['slug']:20s}  z={s['zscore_30d']:+.3f}  score={s['signal_score']:+.4f}")

        return len(signal_rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run daily ML inference → ML_SIGNALS")
    parser.add_argument("--date", type=str, default=None, help="Target date YYYY-MM-DD (default: yesterday)")
    args = parser.parse_args()
    run(target_date=args.date)
