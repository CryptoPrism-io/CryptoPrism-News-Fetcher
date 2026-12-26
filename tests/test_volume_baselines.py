"""The per-coin news baseline is read in one query for every coin."""

from datetime import date
from unittest.mock import MagicMock

import pytest

from ml.features.news_signals import NO_BASELINE, fetch_volume_baselines, volume_baseline


def test_one_query_covers_every_coin():
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [("bitcoin", [10, 20, 30]), ("rare-coin", [2])]

    baselines = fetch_volume_baselines(conn, date(2026, 12, 20))

    assert cursor.execute.call_count == 1
    assert baselines == {"bitcoin": (20, 10.0), "rare-coin": (2, 1.0)}
    assert baselines.get("never-mentioned", NO_BASELINE) == (0.0, 1.0)


def test_a_constant_count_never_divides_by_zero():
    assert volume_baseline([5, 5, 5]) == (5, pytest.approx(0.01))
