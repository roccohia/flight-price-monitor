from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone

from monitor.models import FlightLeg, FlightSegment, Offer
from monitor.trip_monitor import TripConfig, TripStore, is_expired, run_scan


def small_config():
    return TripConfig(
        depart_after=datetime(2026, 12, 18, 18, 30), return_by=date(2026, 12, 22), nights=(4, 4),
        origins={"SIN": 0}, destinations=("BKK",), return_airports={"SIN": 0},
        batch_size=2, cache_hours=8,
    )


class Source:
    def quote(self, origin, dest, depart, **kwargs):
        hour = 19 if origin == "SIN" else 10
        segment = FlightSegment(origin, dest, datetime.combine(depart, datetime.min.time()).replace(hour=hour),
                                datetime.combine(depart, datetime.min.time()).replace(hour=hour + 2), 120, "A320")
        return [Offer(
            route_key=f"{origin}-{dest}-{depart}", price=90, currency="SGD", depart_date=depart,
            return_date=None, carrier="Live Air", stops=0, origin=origin, dest=dest,
            outbound=FlightLeg([origin, dest], [120], [], 120, [segment]),
        )]


class ExpensiveSource(Source):
    def quote(self, origin, dest, depart, **kwargs):
        result = super().quote(origin, dest, depart, **kwargs)
        result[0].price = 160
        return result


def test_scan_queries_batch_builds_rank_and_dry_run_needs_no_telegram(tmp_path):
    store = TripStore(tmp_path / "state.db")
    result = run_scan(small_config(), store, Source(), dry_run=True)
    assert len(result) == 1
    assert result[0].estimated_total == 180
    assert len(store.top_ranked()) == 1


def test_monitor_expires_after_january_fourth():
    cfg = replace(small_config(), return_by=date(2027, 1, 4))
    assert not is_expired(cfg, date(2027, 1, 4))
    assert is_expired(cfg, date(2027, 1, 5))


def test_first_observation_is_a_new_low_even_above_250(tmp_path, capsys):
    store = TripStore(tmp_path / "state.db")
    run_scan(small_config(), store, ExpensiveSource(), dry_run=True)
    assert "曼谷机票提醒" in capsys.readouterr().out
    assert store.previous_low() == 320
