# FlipWatch

A self-hosted **stock and price monitor for trading cards and collectibles** in Mexico and the US. It polls stores through pluggable adapters, keeps the price history in SQLite and sends an alert to Discord, Telegram, ntfy or a webhook **only when something actually changes**: a restock, a real price drop or the best price in 90 days. It never buys anything automatically.

On top of the monitors, a web panel gives each friend in a buying group a personal link with **eBay auction alerts, a wishlist, a shared group order and a Magic price comparison** across four stores.

![Admin panel with demo data from a local test store: results grouped by monitor, with stock, price history and alerts](docs/panel.png)

*Spanish guide (full documentation): [README.es.md](README.es.md). The interface is in Spanish, and the panel is branded **KartonBarato**, the name our buying group uses.*

## Features

- **Adapters** for Shopify stores (`/products.json`), the official eBay Browse API, Best Buy, RSS feeds, generic JSON endpoints, Moxfield/MTGO decklists priced through Scryfall, and a game store's online kiosk. New stores are a small class with a `poll()` method.
- **Change detection, not spam**: each run is diffed against the last known state in SQLite; the first run only learns the state, a product that flickers between in stock and sold out alerts once per cooldown, and every alert carries a 0-100 score based on the 90-day price percentile.
- **Routing per channel** by market (MX/US) and event type (restock, price drop, best price…).
- **Polite by design**: identifiable User-Agent, `robots.txt` respected, per-host rate limits, jittered intervals and `Retry-After` handling. Official APIs are used where they exist.
- **Admin panel** (aiohttp) to add, pause and force-check monitors, see results with photos and price history, and test the notification channels.
- **Friends' pages** with a personal link: up to five eBay auction alerts each (sent to their own ntfy topic), a wishlist that accepts pasted Moxfield lists (validated against Scryfall), and a **group order** that merges everyone's picks, flags conflicts when two people want the last copy and totals the order per person.
- **Magic price comparison** for the same printing across TCGplayer (market), Card Kingdom (NM), Star City Games (by condition) and Polar Jogos (Brazil), built on Scryfall and MTGJSON data and each store's own search.
- **Runs anywhere**: double-click launcher on Windows, `python -m flipwatch` from a terminal, or the included Dockerfile for Railway or any Docker host (with password-protected panel when exposed).

## How it works

```
config.yaml ──► Engine ──► Adapter.poll() ──► [Offer]
                  │                              │
                  │                        Store.diff()   ← SQLite (state + price history)
                  │                              │
                  └──────────────────────► [Event] ──► fan_out ──► Discord / Telegram / ntfy / webhook
```

- **One async worker per target**, each with its own interval and jitter, so a slow store never blocks the others.
- **`Store.diff()`** turns snapshots into events; a cooldown per *(offer, event type)* keeps channels quiet.
- **Price history** powers the `best_price` event ("lowest in 90 days") and the alert score: a −10% on an inflated price means little, the percentile does not lie.

## Quick start

Requires Python 3.10 or newer.

```bash
git clone https://github.com/minicowboy1/flipwatch-monitor.git
cd flipwatch-monitor
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m flipwatch web        # panel + monitors on http://localhost:8080/admin (creates config.yaml and .env)
```

| Command | What it does |
| --- | --- |
| `python -m flipwatch web` | Admin panel and monitors in one process |
| `python -m flipwatch run` | Monitors only, in a loop |
| `python -m flipwatch dry-run` | One cycle that prints events without sending them |
| `python -m flipwatch test-notify` | Sends a test alert to the configured channels |
| `python -m flipwatch adapters` | Lists the available adapters and notifiers |

Configuration lives in `config.yaml` (see [`config.example.yaml`](config.example.yaml)); keys and tokens are read from environment variables (see [`.env.example`](.env.example)), never from the file.

## Tests

The test scripts run fully offline against local fake servers and recorded API responses:

```bash
python tests/test_engine.py   # engine, adapters, panel, friends' pages and group order
python tests/test_precios.py  # price comparison (Scryfall, MTGJSON, Star City Games)
python tests/test_polar.py
python tests/test_scryfall_ritmo.py
python tests/test_borrar_amigos.py
```

## Tech

Python 3.10+, **asyncio** and **aiohttp** (HTTP client and web server), **SQLite**, PyYAML, vanilla HTML/CSS/JS pages with self-hosted fonts, Docker.

## My role

I designed and built FlipWatch with Claude Code for my group of friends, who place card orders together: I defined the problem and the requirements, decided which stores and alerts mattered, tested every version with real monitors and with the group, and decided every change.
