"""A backfilled day is gated by the regime recorded for it, never by today's."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from ml.models import regime


class Conn:
    def __init__(self, row):
        self.row = row

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, _sql, params):
        self.params = params

    def fetchone(self):
        return self.row


@pytest.fixture(autouse=True)
def today(monkeypatch):
    now = SimpleNamespace(regime_state="bull_trend", confidence=1.0)
    monkeypatch.setattr(regime, "get_current_regime", lambda conn: now)


def test_a_past_day_uses_its_recorded_regime():
    conn = Conn(("bear_trend", 0.638))
    assert regime.get_regime_for(conn, "2026-11-15") == ("bear_trend", 0.638)
    assert str(conn.params[0]) == "2026-11-15"


def test_yesterday_uses_the_current_regime():
    yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    assert regime.get_regime_for(Conn(None), str(yesterday)) == ("bull_trend", 1.0)


def test_a_past_day_without_a_regime_is_refused():
    with pytest.raises(regime.MissingRegime):
        regime.get_regime_for(Conn(None), "2026-11-15")
    from ml.inference import hourly_signals

    with pytest.raises(regime.MissingRegime):
        hourly_signals.fetch_regime(Conn(None), "2026-11-15")
