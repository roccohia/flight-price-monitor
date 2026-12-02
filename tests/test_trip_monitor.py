from __future__ import annotations

from datetime import date, datetime, timezone

from monitor.models import FlightLeg, FlightSegment, Offer
from monitor.trip_monitor import (
    TripConfig, TripStore, combine_quotes, confirm_combination, format_combination,
    format_summary, iter_date_pairs, price_band,
)


def config() -> TripConfig:
    return TripConfig(
        depart_after=datetime(2026, 12, 18, 18, 30),
        return_by=date(2027, 1, 4),
        nights=(4, 14),
        origins={"SIN": 0, "JHB": 25, "KUL": 55, "PEN": 75},
        destinations=("BKK", "DMK"),
        return_airports={"SIN": 0, "JHB": 20},
        currency="SGD",
        max_stops=1,
    )


def offer(origin, dest, depart, price, carrier, *, hour=20, stops=0, fetched_at=None):
    seg = FlightSegment(origin, dest, datetime.combine(depart, datetime.min.time()).replace(hour=hour),
                        datetime.combine(depart, datetime.min.time()).replace(hour=hour + 2), 120, "A320")
    return Offer(
        route_key=f"{origin}-{dest}-{depart}", price=price, currency="SGD", depart_date=depart,
        return_date=None, carrier=carrier, stops=stops, origin=origin, dest=dest,
        outbound=FlightLeg([origin, dest], [120], [], 120, [seg]),
        raw={"fetched_at": (fetched_at or datetime(2026, 12, 2, tzinfo=timezone.utc)).isoformat(), "source": "fastflights"},
    )


def test_date_pairs_respect_four_to_fourteen_nights_and_cutoff():
    pairs = list(iter_date_pairs(config()))
    assert (date(2026, 12, 18), date(2026, 12, 22)) in pairs
    assert (date(2026, 12, 21), date(2027, 1, 4)) in pairs
    assert all(4 <= (ret - dep).days <= 14 and ret <= date(2027, 1, 4) for dep, ret in pairs)


def test_first_day_departure_before_1830_is_excluded_and_mixed_airlines_combine():
    cfg = config()
    out_early = offer("SIN", "BKK", date(2026, 12, 18), 100, "Scoot", hour=17)
    out_late = offer("JHB", "DMK", date(2026, 12, 18), 80, "AirAsia", hour=19)
    back = offer("DMK", "SIN", date(2026, 12, 22), 90, "Thai Lion", hour=10)
    combos = combine_quotes([out_early, out_late], [back], cfg)
    assert len(combos) == 1
    assert combos[0].airfare == 170
    assert combos[0].extra_transport_cost == 25
    assert combos[0].estimated_total == 195
    assert combos[0].outbound.carrier != combos[0].inbound.carrier


def test_rejects_more_than_one_stop_and_keeps_return_to_jhb_cost():
    cfg = config()
    outbound = offer("KUL", "BKK", date(2026, 12, 19), 100, "A", stops=2)
    inbound = offer("BKK", "JHB", date(2026, 12, 23), 100, "B")
    assert combine_quotes([outbound], [inbound], cfg) == []

    outbound.stops = 1
    combo = combine_quotes([outbound], [inbound], cfg)[0]
    assert combo.extra_transport_cost == 75
    assert combo.estimated_total == 275


def test_price_bands():
    assert price_band(200) == "极佳"
    assert price_band(250) == "立即提醒"
    assert price_band(300) == "值得购买"
    assert price_band(350) == "可考虑"
    assert price_band(351) == "记录即可"


def test_store_retains_best_ten_without_deleting_observations(tmp_path):
    store = TripStore(tmp_path / "trip.db")
    cfg = config()
    inbound = offer("BKK", "SIN", date(2026, 12, 22), 100, "Back")
    combos = []
    for i in range(12):
        outbound = offer("SIN", "BKK", date(2026, 12, 18), 100 + i, f"A{i}", hour=19)
        combos.extend(combine_quotes([outbound], [inbound], cfg))
    store.save_ranked(combos, limit=10)
    assert len(store.top_ranked(20)) == 10
    assert [c.estimated_total for c in store.top_ranked(20)] == list(range(200, 210))


def test_notification_dedupe_is_per_event_kind(tmp_path):
    store = TripStore(tmp_path / "trip.db")
    now = datetime(2026, 12, 2, tzinfo=timezone.utc)
    assert not store.notified_recently("abc", "under_250", now=now)
    store.mark_notified("abc", "under_250", 220, now=now)
    assert store.notified_recently("abc", "under_250", now=now)
    assert not store.notified_recently("abc", "new_low", now=now)


def test_ranked_fingerprint_keeps_same_carrier_and_date_at_different_times(tmp_path):
    store = TripStore(tmp_path / "trip.db")
    cfg = config()
    outbound = offer("SIN", "BKK", date(2026, 12, 18), 100, "Same Air", hour=19)
    back_early = offer("BKK", "SIN", date(2026, 12, 22), 90, "Same Air", hour=10)
    back_late = offer("BKK", "SIN", date(2026, 12, 22), 95, "Same Air", hour=20)
    store.save_ranked(combine_quotes([outbound], [back_early, back_late], cfg))
    assert [c.estimated_total for c in store.top_ranked()] == [190, 195]


def test_chinese_message_labels_estimates_baggage_time_and_links():
    combo = combine_quotes(
        [offer("JHB", "DMK", date(2026, 12, 18), 80, "AirAsia", hour=19)],
        [offer("DMK", "SIN", date(2026, 12, 22), 90, "Scoot")], config(),
    )[0]
    text = format_combination(combo, rank=1, queried_at=datetime(2026, 12, 2, 9, 15, tzinfo=timezone.utc))
    assert "预计总价：S$195" in text
    assert "额外交通（估算）：S$25" in text
    assert "行李：数据源未提供" in text
    assert "查询时间：2026-12-02 17:15" in text
    assert "google.com/travel/flights" in text
    assert "JHB→DMK" in text and "DMK→SIN" in text


def test_cached_message_uses_oldest_leg_fetch_time_not_send_time():
    out = offer("SIN", "BKK", date(2026, 12, 18), 100, "A", hour=19,
                fetched_at=datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc))
    back = offer("BKK", "SIN", date(2026, 12, 22), 100, "B", hour=10,
                 fetched_at=datetime(2026, 12, 2, 2, 0, tzinfo=timezone.utc))
    text = format_combination(combine_quotes([out], [back], config())[0])
    assert "查询时间：2026-12-02 09:00" in text
    assert "缓存报价" in text


def test_summary_limits_to_five():
    inbound = offer("BKK", "SIN", date(2026, 12, 22), 100, "Back")
    combos = [combine_quotes([offer("SIN", "BKK", date(2026, 12, 18), 80 + i, f"A{i}", hour=19)], [inbound], config())[0]
              for i in range(7)]
    summary = format_summary(combos)
    assert summary.count("💰 总价") == 5
    assert summary.count("行李：") == 1
    assert summary.count('<a href="https://www.google.com/travel/flights?') == 10


def test_low_price_confirmation_requires_two_fresh_leg_queries():
    cfg = config()
    combo = combine_quotes(
        [offer("SIN", "BKK", date(2026, 12, 18), 100, "A", hour=19)],
        [offer("BKK", "SIN", date(2026, 12, 22), 100, "B")], cfg,
    )[0]

    class Source:
        def quote(self, origin, dest, depart, **kwargs):
            price = 105 if origin == "SIN" else 110
            return [offer(origin, dest, depart, price, "confirmed", hour=19)]

    confirmed = confirm_combination(Source(), combo, cfg)
    assert confirmed is not None
    assert confirmed.estimated_total == 215

    class Expensive(Source):
        def quote(self, origin, dest, depart, **kwargs):
            return [offer(origin, dest, depart, 160, "confirmed", hour=19)]

    assert confirm_combination(Expensive(), combo, cfg) is None
