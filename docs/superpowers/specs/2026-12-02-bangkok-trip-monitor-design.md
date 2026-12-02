# Bangkok Trip Monitor Design

## Intent

Monitor economy-class Bangkok trips for one adult, departing SIN/JHB/KUL/PEN and returning to SIN (preferred) or JHB, with departures from 2026-12-18 18:30 Singapore time and return no later than 2027-01-04 after 4–14 nights. Rank by estimated door-to-door cost and notify in Chinese without ever treating synthetic data as live data.

## Constraints and non-goals

- Use the existing `fastflights` Google Flights collector and SQLite/Telegram infrastructure.
- Combine independently quoted one-way tickets so different airlines and airports are supported.
- Permit direct or one-stop flights only. Land transport is only an airport access estimate inside Singapore/Malaysia; no overland routing through Myanmar or southern Thailand is generated.
- Google Flights does not reliably expose baggage rules, booking inventory, or flight numbers through this collector. These fields must be labelled unavailable and never guessed.
- No ticket purchase, payment, or booking automation.
- Telegram secrets stay in `.env` or GitHub Secrets.

## Approach

Add a focused `trip_monitor` module beside the existing generic route monitor. It owns a trip-specific YAML config, a rotating cache of exact-date one-way quotes, combination/ranking rules, low-price notification rules, and Chinese rendering. This avoids destabilizing the existing route database while reusing `FastFlightsSource`, `TelegramClient`, and Google Flights URL generation.

The scheduler is a GitHub Actions workflow with hourly staggered scans, manual dispatch, 08:00/20:00 Singapore summaries, concurrency control, and a hard cutoff after 2027-01-04. SQLite state is restored/persisted on a `monitor-state` branch; cache artifacts are not treated as durable state.

## Data and reliability

Each cached quote records source, live query timestamp, exact query inputs, result status, price, carrier, stop count, segment local times, and generated Google Flights search URL. A scan queries a bounded batch with pacing and exponential backoff, keeps quotes for 24 hours so a full rotating sweep can complete, then recomputes the best ten combinations from unexpired cache entries. A candidate below S$250 is immediately re-queried before notification. Fetch errors remain distinct from valid empty results.

Access estimates are configurable and explicitly marked estimates: SIN S$0, JHB S$25, KUL S$55, PEN S$75 for positioning to departure; returning to JHB adds S$20 to reach Singapore. Ranking uses airfare plus estimates, while messages show both amounts.

## Alerts

Immediate notification occurs for a new all-time low, a configured significant drop, or a confirmed total under S$250. Price bands are: ≤200 excellent, ≤250 alert now, ≤300 worth buying, ≤350 consider, >350 record only. Dedupe uses a combination fingerprint and event type. Scheduled summaries always show the current best five at 08:00 and 20:00 Singapore time.

## Deployment

The workflow uses repository Secrets `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`. It can run without them in dry-run mode for acceptance. State commits are serialized and never contain secrets. GitHub-hosted schedules are best-effort; if Google blocks the shared runner IPs, the same CLI can move to the existing VPS container runtime.
