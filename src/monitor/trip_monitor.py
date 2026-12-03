from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Iterable
from zoneinfo import ZoneInfo

import yaml

from .models import FlightLeg, FlightSegment, Offer
from .notifier import _flights_link
from .sources.base import SourceQueryError
from .telegram import TelegramClient


@dataclass(frozen=True)
class TripConfig:
    depart_after: datetime
    return_by: date
    nights: tuple[int, int]
    origins: dict[str, float]
    destinations: tuple[str, ...]
    return_airports: dict[str, float]
    currency: str = "SGD"
    max_stops: int = 1
    adults: int = 1
    batch_size: int = 12
    cache_hours: int = 8
    confirm_below: float = 250.0
    significant_drop_pct: float = 10.0


@dataclass
class TripCombination:
    outbound: Offer
    inbound: Offer
    extra_transport_cost: float
    extra_transport_note: str

    @property
    def airfare(self) -> float:
        return self.outbound.price + self.inbound.price

    @property
    def estimated_total(self) -> float:
        return self.airfare + self.extra_transport_cost

    @property
    def nights(self) -> int:
        return (self.inbound.depart_date - self.outbound.depart_date).days

    @property
    def queried_at(self) -> datetime | None:
        values = []
        for offer in (self.outbound, self.inbound):
            raw = offer.raw.get("fetched_at") if offer.raw else None
            if raw:
                value = datetime.fromisoformat(raw)
                values.append(value if value.tzinfo else value.replace(tzinfo=timezone.utc))
        return min(values) if len(values) == 2 else None

    @property
    def fingerprint(self) -> str:
        def schedule(offer: Offer) -> str:
            if not offer.outbound:
                return ""
            return ",".join(
                f"{s.origin}-{s.dest}-{s.departure_local.isoformat()}-{s.arrival_local.isoformat()}"
                for s in offer.outbound.segments
            )
        value = "|".join((
            self.outbound.origin or "", self.outbound.dest or "", self.outbound.depart_date.isoformat(),
            self.outbound.carrier, schedule(self.outbound), self.inbound.origin or "", self.inbound.dest or "",
            self.inbound.depart_date.isoformat(), self.inbound.carrier, schedule(self.inbound),
        ))
        return hashlib.sha256(value.encode()).hexdigest()[:20]


@dataclass(frozen=True)
class QueryTask:
    origin: str
    dest: str
    depart: date

    @property
    def key(self) -> str:
        return f"{self.origin}-{self.dest}-{self.depart.isoformat()}"


def load_config(path: Path | str) -> TripConfig:
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    return TripConfig(
        depart_after=datetime.fromisoformat(raw["depart_after"]),
        return_by=date.fromisoformat(raw["return_by"]),
        nights=tuple(raw["nights"]),
        origins={k: float(v) for k, v in raw["origins"].items()},
        destinations=tuple(raw["destinations"]),
        return_airports={k: float(v) for k, v in raw["return_airports"].items()},
        currency=raw.get("currency", "SGD"), adults=int(raw.get("adults", 1)),
        max_stops=int(raw.get("max_stops", 1)), batch_size=int(raw.get("batch_size", 12)),
        cache_hours=int(raw.get("cache_hours", 8)), confirm_below=float(raw.get("confirm_below", 250)),
        significant_drop_pct=float(raw.get("significant_drop_pct", 10)),
    )


def iter_date_pairs(config: TripConfig) -> Iterable[tuple[date, date]]:
    dep = config.depart_after.date()
    last_depart = config.return_by - timedelta(days=config.nights[0])
    while dep <= last_depart:
        for nights in range(config.nights[0], config.nights[1] + 1):
            ret = dep + timedelta(days=nights)
            if ret <= config.return_by:
                yield dep, ret
        dep += timedelta(days=1)


def all_query_tasks(config: TripConfig) -> list[QueryTask]:
    tasks = set()
    for dep, ret in iter_date_pairs(config):
        for origin in config.origins:
            for dest in config.destinations:
                tasks.add(QueryTask(origin, dest, dep))
        for dest in config.destinations:
            for airport in config.return_airports:
                tasks.add(QueryTask(dest, airport, ret))
    return sorted(tasks, key=lambda t: (t.depart, t.origin, t.dest))


def _first_departure_allowed(offer: Offer, config: TripConfig) -> bool:
    if offer.depart_date != config.depart_after.date():
        return True
    if not offer.outbound or not offer.outbound.segments:
        return False
    return offer.outbound.segments[0].departure_local.time() >= config.depart_after.time()


def combine_quotes(outbounds: Iterable[Offer], inbounds: Iterable[Offer], config: TripConfig) -> list[TripCombination]:
    results: list[TripCombination] = []
    for out in outbounds:
        if out.stops > config.max_stops or not _first_departure_allowed(out, config):
            continue
        if out.origin not in config.origins or out.dest not in config.destinations:
            continue
        for back in inbounds:
            if back.stops > config.max_stops or back.origin != out.dest or back.dest not in config.return_airports:
                continue
            nights = (back.depart_date - out.depart_date).days
            if not config.nights[0] <= nights <= config.nights[1] or back.depart_date > config.return_by:
                continue
            access = config.origins[out.origin] + config.return_airports[back.dest]
            parts = []
            if config.origins[out.origin]:
                parts.append(f"前往{out.origin}机场估算 S${config.origins[out.origin]:.0f}")
            if config.return_airports[back.dest]:
                parts.append(f"从{back.dest}返回新加坡估算 S${config.return_airports[back.dest]:.0f}")
            results.append(TripCombination(out, back, access, "；".join(parts) or "无额外接驳估算"))
    return sorted(results, key=lambda c: (c.estimated_total, c.nights))


def price_band(total: float) -> str:
    if total <= 200:
        return "极佳"
    if total <= 250:
        return "立即提醒"
    if total <= 300:
        return "值得购买"
    if total <= 350:
        return "可考虑"
    return "记录即可"


def _leg_line(label: str, offer: Offer, *, compact: bool = False) -> str:
    route = f"{offer.origin}→{offer.dest}"
    when = offer.depart_date.strftime("%m/%d") if compact else offer.depart_date.isoformat()
    timing = ""
    if offer.outbound and offer.outbound.segments:
        first, last = offer.outbound.segments[0], offer.outbound.segments[-1]
        timing = f" {first.departure_local:%H:%M}–{last.arrival_local:%H:%M}"
        if compact and last.arrival_local.date() > first.departure_local.date():
            timing += f" (+{(last.arrival_local.date() - first.departure_local.date()).days}天)"
    stops = "直飞" if offer.stops == 0 else f"{offer.stops}次中转"
    if compact:
        return f"{label} {route}  {when}{timing}  {offer.carrier}  {stops}  S${offer.price:.0f}"
    return f"{label}：{route} · {when}{timing} · {offer.carrier} · {stops} · S${offer.price:.0f}"


def format_combination(combo: TripCombination, *, rank: int | None = None,
                       queried_at: datetime | None = None) -> str:
    cached_time = combo.queried_at
    queried_at = queried_at or cached_time or datetime.now(timezone.utc)
    if queried_at.tzinfo is None:
        queried_at = queried_at.replace(tzinfo=timezone.utc)
    local = queried_at.astimezone(ZoneInfo("Asia/Singapore"))
    title = f"#{rank} " if rank is not None else ""
    out_link = _flights_link(combo.outbound.origin or "", combo.outbound.dest or "",
                             combo.outbound.depart_date, currency="SGD")
    in_link = _flights_link(combo.inbound.origin or "", combo.inbound.dest or "",
                            combo.inbound.depart_date, currency="SGD")
    return "\n".join((
        f"✈️ {title}{price_band(combo.estimated_total)}",
        f"💰 预计总价：S${combo.estimated_total:.0f}（机票 S${combo.airfare:.0f}）",
        f"🚌 额外交通（估算）：S${combo.extra_transport_cost:.0f} · {combo.extra_transport_note}",
        f"🌙 {combo.nights}晚",
        _leg_line("去程", combo.outbound),
        _leg_line("回程", combo.inbound),
        "🧳 行李：数据源未提供，请在购票页复核",
        f"🕒 查询时间：{local:%Y-%m-%d %H:%M}（新加坡时间，Google Flights缓存报价）",
        f"🔗 去程 {out_link}",
        f"🔗 回程 {in_link}",
    ))


def format_summary(combos: Iterable[TripCombination], *, limit: int = 5,
                   queried_at: datetime | None = None) -> str:
    selected = sorted(combos, key=lambda c: c.estimated_total)[:limit]
    from html import escape

    header = f"📊 曼谷机票性价比 Top {limit}"
    if not selected:
        return header + "\n当前没有有效的报价组合。"
    times = [c.queried_at for c in selected if c.queried_at]
    stamp = queried_at or (min(times) if times else None)
    local = stamp.astimezone(ZoneInfo("Asia/Singapore")) if stamp else None
    when = f"{local:%Y-%m-%d %H:%M}（新加坡时间，以最早缓存报价为准）" if local else "未记录"
    common_access = len({c.extra_transport_note for c in selected}) == 1
    access = escape(selected[0].extra_transport_note) if common_access else "按组合列示"
    lines = [
        header, f"查询时间：{when}", "行李：数据源均未提供，购票时请复核",
        f"额外交通：{access}（已计入总价）", "", "━━━━━━━━━━━━━━━━━━━━",
    ]
    for rank, combo in enumerate(selected, 1):
        links = []
        for label, offer in (("去程", combo.outbound), ("回程", combo.inbound)):
            url = _flights_link(offer.origin or "", offer.dest or "", offer.depart_date, currency=offer.currency)
            links.append(f'<a href="{escape(url, quote=True)}">{label}</a>')
        lines.extend([
            "", f"✈️ #{rank} · {price_band(combo.estimated_total)} · {combo.nights}晚",
            f"💰 总价 S${combo.estimated_total:.0f}（机票 S${combo.airfare:.0f}）",
            escape(_leg_line("去程", combo.outbound, compact=True)),
            escape(_leg_line("回程", combo.inbound, compact=True)),
        ])
        if not common_access:
            lines.append(f"额外交通：{escape(combo.extra_transport_note)}")
        lines.append("🔗 " + " · ".join(links))
    return "\n".join(lines)


def confirm_combination(source, combo: TripCombination, config: TripConfig) -> TripCombination | None:
    out = source.quote(combo.outbound.origin, combo.outbound.dest, combo.outbound.depart_date,
                       adults=config.adults, currency=config.currency, route_key=combo.outbound.route_key)
    back = source.quote(combo.inbound.origin, combo.inbound.dest, combo.inbound.depart_date,
                        adults=config.adults, currency=config.currency, route_key=combo.inbound.route_key)
    confirmed = combine_quotes(out, back, config)
    if not confirmed:
        return None
    best = confirmed[0]
    return best if best.estimated_total <= config.confirm_below else None


def _offer_dict(o: Offer) -> dict:
    segments = []
    if o.outbound:
        segments = [{"origin": s.origin, "dest": s.dest,
                     "departure_local": s.departure_local.isoformat(),
                     "arrival_local": s.arrival_local.isoformat(),
                     "duration_minutes": s.duration_minutes, "aircraft": s.aircraft}
                    for s in o.outbound.segments]
    return {"route_key": o.route_key, "price": o.price, "currency": o.currency,
            "depart_date": o.depart_date.isoformat(), "carrier": o.carrier, "stops": o.stops,
            "origin": o.origin, "dest": o.dest, "raw": o.raw, "segments": segments}


def _offer_from_dict(d: dict) -> Offer:
    segments = [FlightSegment(s["origin"], s["dest"], datetime.fromisoformat(s["departure_local"]),
                              datetime.fromisoformat(s["arrival_local"]), s["duration_minutes"], s.get("aircraft"))
                for s in d.get("segments", [])]
    leg = None
    if segments:
        airports = [segments[0].origin] + [s.dest for s in segments]
        durations = [s.duration_minutes for s in segments]
        leg = FlightLeg(airports, durations, [], sum(durations), segments)
    return Offer(route_key=d["route_key"], price=d["price"], currency=d["currency"],
                 depart_date=date.fromisoformat(d["depart_date"]), return_date=None,
                 carrier=d["carrier"], stops=d["stops"], origin=d["origin"], dest=d["dest"],
                 raw=d.get("raw", {}), outbound=leg)


class TripStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.executescript("""
        CREATE TABLE IF NOT EXISTS ranked_trip_offers (
          fingerprint TEXT PRIMARY KEY, total REAL NOT NULL, payload TEXT NOT NULL, queried_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS trip_kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS trip_scan_history (
          id INTEGER PRIMARY KEY, scanned_at TEXT NOT NULL, total REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS trip_notifications (
          fingerprint TEXT NOT NULL, kind TEXT NOT NULL, price REAL NOT NULL, sent_at TEXT NOT NULL,
          PRIMARY KEY(fingerprint, kind)
        );
        CREATE TABLE IF NOT EXISTS trip_quote_cache (
          query_key TEXT PRIMARY KEY, status TEXT NOT NULL, payload TEXT NOT NULL, queried_at TEXT NOT NULL
        );
        """)
        self.conn.commit()

    def save_ranked(self, combos: Iterable[TripCombination], limit: int = 10) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute("DELETE FROM ranked_trip_offers")
        for combo in combos:
            payload = {"outbound": _offer_dict(combo.outbound), "inbound": _offer_dict(combo.inbound),
                       "extra_transport_cost": combo.extra_transport_cost,
                       "extra_transport_note": combo.extra_transport_note}
            self.conn.execute("INSERT OR REPLACE INTO ranked_trip_offers VALUES (?,?,?,?)",
                              (combo.fingerprint, combo.estimated_total, json.dumps(payload), now))
        rows = self.conn.execute("SELECT fingerprint FROM ranked_trip_offers ORDER BY total, queried_at DESC").fetchall()
        for (fingerprint,) in rows[limit:]:
            self.conn.execute("DELETE FROM ranked_trip_offers WHERE fingerprint=?", (fingerprint,))
        self.conn.commit()

    def top_ranked(self, limit: int = 10) -> list[TripCombination]:
        rows = self.conn.execute("SELECT payload FROM ranked_trip_offers ORDER BY total, queried_at DESC LIMIT ?", (limit,)).fetchall()
        result = []
        for (payload,) in rows:
            d = json.loads(payload)
            result.append(TripCombination(_offer_from_dict(d["outbound"]), _offer_from_dict(d["inbound"]),
                                          d["extra_transport_cost"], d["extra_transport_note"]))
        return result

    def save_quotes(self, task: QueryTask, offers: list[Offer], *, status: str = "ok",
                    queried_at: datetime | None = None) -> None:
        queried_at = queried_at or datetime.now(timezone.utc)
        payload = json.dumps([_offer_dict(o) for o in offers])
        self.conn.execute("INSERT OR REPLACE INTO trip_quote_cache VALUES (?,?,?,?)",
                          (task.key, status, payload, queried_at.isoformat()))
        self.conn.commit()

    def cached_quotes(self, *, max_age_hours: int, now: datetime | None = None) -> list[Offer]:
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=max_age_hours)
        rows = self.conn.execute("SELECT payload, queried_at FROM trip_quote_cache WHERE status='ok'").fetchall()
        offers = []
        for payload, queried_at in rows:
            seen = datetime.fromisoformat(queried_at)
            if seen.tzinfo is None:
                seen = seen.replace(tzinfo=timezone.utc)
            if seen < cutoff:
                continue
            for item in json.loads(payload):
                item.setdefault("raw", {})["fetched_at"] = seen.isoformat()
                item["raw"]["source"] = "fastflights"
                offers.append(_offer_from_dict(item))
        return offers

    def cursor(self) -> int:
        row = self.conn.execute("SELECT v FROM trip_kv WHERE k='query_cursor'").fetchone()
        return int(row[0]) if row else 0

    def set_cursor(self, value: int) -> None:
        self.conn.execute("INSERT OR REPLACE INTO trip_kv VALUES ('query_cursor', ?)", (str(value),))
        self.conn.commit()

    def previous_low(self) -> float | None:
        row = self.conn.execute("SELECT v FROM trip_kv WHERE k='all_time_low'").fetchone()
        return float(row[0]) if row else None

    def update_low(self, value: float) -> None:
        previous = self.previous_low()
        if previous is None or value < previous:
            self.conn.execute("INSERT OR REPLACE INTO trip_kv VALUES ('all_time_low', ?)", (str(value),))
            self.conn.commit()

    def notified_recently(self, fingerprint: str, kind: str, *, hours: int = 24,
                          now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=hours)
        row = self.conn.execute(
            "SELECT sent_at FROM trip_notifications WHERE fingerprint=? AND kind=?",
            (fingerprint, kind),
        ).fetchone()
        if not row:
            return False
        sent = datetime.fromisoformat(row[0])
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        return sent >= cutoff

    def mark_notified(self, fingerprint: str, kind: str, price: float,
                      *, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        self.conn.execute("INSERT OR REPLACE INTO trip_notifications VALUES (?,?,?,?)",
                          (fingerprint, kind, price, now.isoformat()))
        self.conn.commit()


DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "config" / "bangkok-trip.yaml"


def is_expired(config: TripConfig, today: date | None = None) -> bool:
    return (today or datetime.now(ZoneInfo("Asia/Singapore")).date()) > config.return_by


def _send(text: str, dry_run: bool) -> None:
    if dry_run:
        print(text)
        return
    TelegramClient().send_message(text)


def run_scan(config: TripConfig, store: TripStore, source, *, dry_run: bool = False,
             acceptance: bool = False) -> list[TripCombination]:
    if is_expired(config):
        print("[trip-monitor] monitoring window expired; no query performed")
        return []
    tasks = all_query_tasks(config)
    cursor = store.cursor() % len(tasks)
    batch_size = len(tasks) if acceptance else min(config.batch_size, len(tasks))
    batch = [tasks[(cursor + i) % len(tasks)] for i in range(batch_size)]
    for task in batch:
        try:
            offers = source.quote(task.origin, task.dest, task.depart, adults=config.adults,
                                  currency=config.currency, route_key=task.key)
            offers = [o for o in offers if o.stops <= config.max_stops]
            store.save_quotes(task, offers, status="ok")
        except SourceQueryError as exc:
            print(f"[trip-monitor] source error {task.key}: {exc}")
            store.save_quotes(task, [], status="error")
    store.set_cursor((cursor + batch_size) % len(tasks))
    quotes = store.cached_quotes(max_age_hours=config.cache_hours)
    outbound = [o for o in quotes if o.origin in config.origins and o.dest in config.destinations]
    inbound = [o for o in quotes if o.origin in config.destinations and o.dest in config.return_airports]
    combos = combine_quotes(outbound, inbound, config)[:10]
    store.save_ranked(combos, limit=10)
    scanned_at = datetime.now(ZoneInfo("Asia/Singapore")).isoformat(timespec="minutes")
    with store.conn:
        store.conn.execute("INSERT OR REPLACE INTO trip_kv VALUES ('last_scan', ?)", (scanned_at,))
        if combos:
            store.conn.execute("INSERT INTO trip_scan_history(scanned_at,total) VALUES (?,?)",
                               (scanned_at, combos[0].estimated_total))
    if combos:
        previous = store.previous_low()
        best = combos[0]
        is_new_low = previous is None or best.estimated_total < previous
        significant = previous is not None and best.estimated_total <= previous * (1 - config.significant_drop_pct / 100)
        kinds = []
        if best.estimated_total <= config.confirm_below:
            kinds.append("under_250")
        if is_new_low:
            kinds.append("new_low")
        if significant:
            kinds.append("significant_drop")
        pending = [kind for kind in kinds if not store.notified_recently(best.fingerprint, kind)]
        if pending:
            confirmed = confirm_combination(source, best, config) if best.estimated_total <= config.confirm_below else best
            if confirmed:
                _send("🚨 曼谷机票提醒\n\n" + format_combination(confirmed), dry_run)
                if not dry_run:
                    for kind in pending:
                        store.mark_notified(best.fingerprint, kind, confirmed.estimated_total)
        store.update_low(best.estimated_total)
    return combos


BOT_COMMANDS = {
    "start": "启动及使用说明", "search": "查询最低价机票", "top": "查看最便宜的组合",
    "status": "查看运行状态", "history": "查看价格历史", "settings": "查看或修改提醒阈值",
    "pause": "暂停定时监控", "resume": "恢复定时监控",
}


def route_scope(config: TripConfig, argument: str) -> TripConfig:
    from dataclasses import replace

    fields = argument.upper().split()
    if not 1 <= len(fields) <= 2:
        raise ValueError("用法：/top SG BKK 或 /search SG BKK。出发地支持 SG、MY、SIN、JHB、KUL、PEN，可用逗号组合。")
    codes = set()
    for code in fields[0].split(","):
        codes.update({"SG": ("SIN",), "MY": ("JHB", "KUL", "PEN")}.get(code, (code,)))
    destinations = tuple(fields[1].split(",")) if len(fields) == 2 else config.destinations
    if not codes <= config.origins.keys() or not set(destinations) <= set(config.destinations):
        raise ValueError("出发地支持 SG、MY、SIN、JHB、KUL、PEN。目的地支持 BKK、DMK。")
    return replace(config, origins={k: v for k, v in config.origins.items() if k in codes},
                   destinations=destinations)


def route_results(config, store, source=None):
    if source is not None:
        tasks = all_query_tasks(config)
        key = "route_cursor:" + ",".join(config.origins) + ":" + ",".join(config.destinations)
        row = store.conn.execute("SELECT v FROM trip_kv WHERE k=?", (key,)).fetchone()
        cursor = int(row[0]) if row else 0
        size = min(config.batch_size, len(tasks))
        for i in range(size):
            task = tasks[(cursor + i) % len(tasks)]
            try:
                quotes = source.quote(task.origin, task.dest, task.depart, adults=config.adults,
                                      currency=config.currency, route_key=task.key)
                store.save_quotes(task, quotes)
            except SourceQueryError:
                print(f"[trip-monitor] targeted source error: {task.key}", flush=True)
        if tasks:
            with store.conn:
                store.conn.execute("INSERT OR REPLACE INTO trip_kv VALUES (?,?)",
                                   (key, str((cursor + size) % len(tasks))))
    quotes = store.cached_quotes(max_age_hours=config.cache_hours)
    outbound = [o for o in quotes if o.origin in config.origins and o.dest in config.destinations]
    inbound = [o for o in quotes if o.origin in config.destinations and o.dest in config.return_airports]
    return combine_quotes(outbound, inbound, config)


def poll_commands(config, store, source, client):
    from dataclasses import replace
    from .notifier import esc

    def get(key):
        row = store.conn.execute("SELECT v FROM trip_kv WHERE k=?", (key,)).fetchone()
        return row[0] if row else None

    def put(key, value):
        with store.conn:
            store.conn.execute("INSERT OR REPLACE INTO trip_kv VALUES (?,?)", (key, str(value)))

    config = replace(config, confirm_below=float(get("alert_threshold") or config.confirm_below))
    updates = client.get_updates(offset=int(get("telegram_offset") or 0))
    searched = False
    for update in updates:
        msg = update.get("message", {})
        chat = msg.get("chat", {})
        sender = msg.get("from", {})
        if chat.get("type") == "private" and str(chat.get("id")) == client.chat_id and sender.get("id") == chat.get("id"):
            parts = msg.get("text", "").split(maxsplit=1)
            command = parts[0].split("@", 1)[0] if parts else ""
            reply = None
            if command == "/start":
                reply = "Flight Hunter\n" + "\n".join(f"/{k} · {v}" for k, v in BOT_COMMANDS.items())
                reply += "\n\n按路线筛选：/top SG BKK\n刷新指定路线：/search SG BKK\n多个出发地：/top SG,MY BKK"
            elif command in {"/top", "/search"} and len(parts) == 2:
                try:
                    scoped = route_scope(config, parts[1])
                except ValueError as exc:
                    reply = esc(exc)
                else:
                    if command == "/search":
                        client.send_message("正在刷新所选出发地和目的地的一批报价。")
                    combos = route_results(scoped, store, source if command == "/search" else None)
                    reply = format_summary(combos, limit=3)
            elif command == "/top":
                reply = format_summary(store.top_ranked(3), limit=3)
            elif command == "/status":
                reply = ("监控已暂停" if get("paused") == "1" else "监控已启用") + "\n上次扫描：" + (get("last_scan") or "尚无记录")
            elif command == "/history":
                rows = store.conn.execute("SELECT scanned_at,total FROM trip_scan_history ORDER BY id DESC LIMIT 10")
                reply = "最近扫描最低价\n" + ("\n".join(f"{when} · S${price:.0f}" for when, price in rows) or "暂无记录")
            elif command in {"/pause", "/resume"}:
                put("paused", int(command == "/pause"))
                reply = "已暂停定时监控。" if command == "/pause" else "已恢复定时监控。"
            elif command == "/settings":
                if len(parts) == 2:
                    value = parts[1].strip()
                    if value.isascii() and value.isdigit() and len(value) <= 3 and 1 <= int(value) <= 350:
                        put("alert_threshold", int(value))
                        config = replace(config, confirm_below=int(value))
                reply = f"提醒阈值 S${config.confirm_below:g}。用 /settings 250 修改。"
            elif command == "/search":
                searched = True
                client.send_message("开始刷新一批航线，随后返回当前最低组合。")
                combos = run_scan(config, store, source)
                reply = format_summary(combos, limit=3)
            if reply:
                client.send_message(reply if command in {"/top", "/search"} else esc(reply))
                print(f"[trip-monitor] Telegram accepted reply for {command}", flush=True)
        put("telegram_offset", update["update_id"] + 1)
    return config, get("paused") == "1", searched


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("scan", "summary", "acceptance", "poll"))
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--db", default=os.environ.get("TRIP_MONITOR_DB", "data/bangkok-trip.db"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = load_config(args.config)
    store = TripStore(args.db)
    if is_expired(config):
        print("[trip-monitor] monitoring window expired; stopped")
        return
    from .sources.fastflights import FastFlightsSource
    source = FastFlightsSource(language="en-US")
    if not args.dry_run:
        config, paused, searched = poll_commands(config, store, source, TelegramClient())
        if paused or (searched and args.mode == "scan"):
            return
    if args.mode == "poll":
        return
    if args.mode == "summary":
        _send(format_summary(store.top_ranked(5)), args.dry_run)
        return
    combos = run_scan(config, store, source, dry_run=args.dry_run, acceptance=args.mode == "acceptance")
    if args.mode == "acceptance":
        print(format_summary(combos, limit=10))


if __name__ == "__main__":
    main()
