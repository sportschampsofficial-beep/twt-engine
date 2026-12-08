# CLAUDE.md – twt-meme-engine

Zero-cost, automated **X/Twitter → meme-coin signal engine**. It watches selected X profiles,
pulls token contract addresses and `$TICKER`s out of new tweets, checks them for liquidity and
rug risk on DexScreener, logs each signal to SQLite and CSV, sends a Telegram alert, and later
checks whether the price went **UP / DOWN / NEUTRAL**.

**Hard constraint: everything must stay free.** Do not add the paid X API, paid scrapers, paid
LLM APIs (OpenAI/Anthropic/etc.), or paid data providers. Allowed: cookie-session scraping
(twscrape), the DexScreener public API and the Telegram Bot API.

---

## Architecture

```
config/targets.json ─┐
                     ▼
  ┌──────────────────────────────┐   RawTweet    ┌──────────────────────────┐
  │ src/twitter/watcher.py       │ ────────────► │ asyncio.Queue            │
  │  TwscrapeSource (cookies,    │               └────────────┬─────────────┘
  │  account-pool rotation)      │                            │ N workers
  │  TwitterWatcher (dedup:      │                            ▼
  │  LRU set + SQLite, backoff)  │      ┌──────────────────────────────────────┐
  └──────────────────────────────┘      │ src/engine.py  SignalProcessor        │
                                        │  1. parser.parse_tweet  (CA/$TICKER)  │
                                        │  2. dexi  token lookup / search       │
                                        │  3. safety.SafetyGate.evaluate        │
                                        │  4. tracker.record_signal (DB + CSV)  │
                                        │  5. telegram.send(alert)              │
                                        └──────────────────────────────────────┘
  ┌──────────────────────────────┐
  │ src/intelligence/evaluator.py│  every scan_interval: PENDING signals older than
  │  OutcomeEvaluator daemon     │  evaluation_delay → re-price → POSITIVE/NEGATIVE/NEUTRAL
  └──────────────────────────────┘  → tracker.update_evaluation (+ optional Telegram follow-up)
```

| Module | Responsibility |
|---|---|
| `src/twitter/parser.py` | Regex extraction: Solana Base58 CAs (32–44 chars, **decoded and checked to be 32 bytes**), EVM `0x`+40 hex, cashtags `$[A-Za-z0-9]{2,10}` (must contain a letter, so `$100` is not a ticker). URLs are removed first; CAs inside known DEX/explorer URLs (dexscreener, pump.fun, birdeye, …) are kept. |
| `src/twitter/watcher.py` | `TweetSource` protocol + `TwscrapeSource` (twscrape, cookie auth, automatic account rotation). `TwitterWatcher`: limited concurrency, random jitter, per-handle exponential backoff, global pause on rate limits, two-level dedup, and a first poll that only marks existing tweets as seen. |
| `src/intelligence/dexi.py` | `DexScreenerClient`: `/latest/dex/tokens/{address}` and `/latest/dex/search?q=`. Client-side rate limiter, retries, 429 handling. `pick_best_pair` = highest liquidity among exact base-token / symbol matches. |
| `src/intelligence/safety.py` | `SafetyGate`: pure, testable rules. It lists every rule a token fails, plus warnings. |
| `src/intelligence/evaluator.py` | `OutcomeEvaluator` background loop. |
| `src/storage/tracker.py` | `SignalTracker` (SQLite in WAL mode, run off the event loop via `asyncio.to_thread`) and the `compute_outcome()` pure function. |
| `src/notifications/telegram.py` | MarkdownV2 formatting with full escaping, 429 retry, falls back to plain text if Telegram rejects the markdown, log-only mode when not configured. |
| `src/engine.py` | Loads `.env` + YAML + JSON, wires all components, handles graceful SIGINT/SIGTERM shutdown, provides the CLI. |

### Key design decisions
- **At-most-once alerts:** tweets are marked processed in SQLite *before* they are queued, so a
  crash never re-sends an alert. The trade-off is that a tweet in flight during a crash is lost.
- **Entry and exit prices come from the same pair:** the evaluator re-prices `pair_address`
  first, so the before/after comparison uses the same pool.
- **Rugs count as losses:** if a token has no pairs at all after `max_attempts`, it resolves as
  `NEGATIVE` at `-100%` with note `no_pairs` (setting: `dead_token_is_negative`). Other repeated
  failures resolve as `NEUTRAL` with note `price_unavailable`, so nothing stays PENDING forever.
- **Token cooldown:** the same token tweeted by several influencers triggers only one alert per
  `token_cooldown_seconds`.
- Tickers are only resolved when the tweet has **no** CA (`resolve_tickers_when_ca_present: false`),
  because ticker matches are much noisier than direct CAs.

---

## Setup

```bash
cd twt-meme-engine
python3.11 -m venv .venv && source .venv/bin/activate   # Python 3.11+
pip install -r requirements.txt
cp .env.example .env          # then fill in TWITTER_ACCOUNTS / TELEGRAM_*
```

`TWITTER_ACCOUNTS` format: `username:auth_token:ct0;username2:auth_token2:ct0_2`. Get the
`auth_token` and `ct0` cookies from a logged-in x.com browser session (DevTools → Application →
Cookies). Use **burner accounts**: cookie scraping breaks X's ToS and accounts can be locked.
More accounts mean more throughput, because twscrape rotates them and locks each one only for
its own rate-limit window.

Edit `config/targets.json` (`{"handles": [...]}`) and `config/settings.yaml`.

## Run

```bash
python src/engine.py                  # full engine (watcher + evaluator + workers)
python src/engine.py --dry-run        # never send Telegram; alerts go to the log
python src/engine.py --stats          # win-rate / per-influencer performance JSON
python src/engine.py --evaluate-once  # one evaluator pass, then exit
python -m src.storage.tracker export data/snapshot.csv   # one row per signal
```

`LOG_LEVEL=DEBUG` in `.env` gives detailed logs. Stop with Ctrl+C; the engine drains the
queue (up to 30 s) before it exits.

## Running 24/7 (production)

Full step-by-step guide: **`DEPLOY.md`** (free Oracle Cloud server, or Docker).

- `deploy/install.sh`: one-command Ubuntu installer. Sets up the venv, runs the tests and
  installs + enables the `twt-engine` systemd service (`Restart=always`, starts on boot).
- `deploy/update.sh`: `git pull`, reinstall requirements, run the tests, restart the service.
- `deploy/twt-engine.service`: unit template (`__USER__` / `__DIR__` filled in by the installer).
- `Dockerfile` + `docker-compose.yml`: alternative, `restart: unless-stopped`, with `./data`
  mounted as a volume.

**Laptop copy of signals:** the tracker rewrites `storage.txt_path` (`data/signals.txt`, a
plain log produced by `render_text_report`: one `time | $SYMBOL | OUTCOME` line plus the quoted tweet per signal, newest first) after every signal and evaluation. It writes
to a temporary file and then renames it, so readers never see a half-written file.
`laptop/sync-signals.ps1` (Windows Task Scheduler) and `laptop/sync-signals.sh` (cron) pull it
plus the CSV every 5 minutes with scp (`-Install` / `--install`).

**Health monitoring** (`Engine._monitor`, settings under `engine:`). On Telegram it sends:
- a message on every (re)start (`startup_message`);
- a heartbeat every `heartbeat_hours` (6), with uptime, minutes since the last successful X
  read, failing handles and 24 h signal counts and win rate;
- a one-time **"X feed is DOWN"** alert when X has not been read for `stale_alert_minutes` (30),
  usually because cookies expired, and a recovery message when it works again.

The watcher keeps `last_success_at`, `last_error` and `tweets_emitted` for this.

## Evaluation interval settings (`config/settings.yaml → evaluator`)

| Key | Default | Meaning |
|---|---|---|
| `evaluation_delay_minutes` | `15` | How old a signal must be before it is evaluated |
| `scan_interval_seconds` | `60` | How often the daemon looks for due signals |
| `threshold_pct` | `2.0` | `≥ +2%` POSITIVE, `≤ −2%` NEGATIVE, otherwise NEUTRAL |
| `max_attempts` | `5` | Failed price fetches before the signal is resolved anyway |
| `dead_token_is_negative` | `true` | No pairs left → NEGATIVE at −100% |
| `notify_outcomes` | `true` | Send a Telegram follow-up with the verdict |

Formula: `price_change_pct = ((current_price - entry_price) / entry_price) * 100`, rounded to 4 dp.

Other important settings: `twitter.poll_interval_seconds` (60), `twitter.max_concurrent_requests`
(2, keep low), `safety.min_liquidity_usd` (3000), `safety.min_m5_volume_usd` / `min_m5_txns`
(FOMO check: a token passes if *either* threshold is met), `safety.require_spike`.

## Data & CSV export spec

SQLite `data/signals.db` is the source of truth:

- `signals`: `id, timestamp, tweet_id, influencer_handle, tweet_text, token_symbol,
  contract_address, chain_id, pair_address, detection_type, liquidity_usd, entry_price_usd,
  evaluation_timestamp, eval_price_usd, price_change_pct, outcome, eval_attempts, notes, dex_url`.
  `UNIQUE(tweet_id, contract_address)`.
- `processed_tweets`: `tweet_id (PK), influencer_handle, processed_at` (used for dedup).

`data/signals.csv` is an **append-only event log** (UTF-8, comma-separated, header row,
tweet text flattened to a single line):

| column | notes |
|---|---|
| `event` | `SIGNAL` (row written when the signal is created) or `EVALUATED` (outcome known) |
| `signal_id` | joins the two events of one signal |
| `timestamp` | ISO-8601 UTC signal time, e.g. `2026-12-08T16:25:04+00:00` |
| `tweet_id`, `influencer_handle`, `tweet_text` | source tweet |
| `token_symbol`, `contract_address`, `chain_id`, `pair_address`, `detection_type` | `DIRECT_CA` / `TICKER_MATCH` |
| `liquidity_usd`, `entry_price_usd` | at signal time |
| `evaluation_timestamp`, `eval_price_usd`, `price_change_pct` | empty until evaluated |
| `outcome` | `PENDING`, `POSITIVE`, `NEGATIVE`, `NEUTRAL` |
| `notes`, `dex_url` | evaluator notes / chart link |

For a de-duplicated one-row-per-signal file use the `export` command above (`event = SNAPSHOT`).

## Tests

```bash
pytest            # whole suite (no network needed; all I/O is faked)
pytest -q tests/test_parser.py
pytest -k outcome -v
```

- `tests/test_parser.py`: CA / cashtag extraction and false-positive guards
- `tests/test_safety.py`: gatekeeper rules, DexScreener JSON parsing, pair selection
- `tests/test_tracker.py`: SQLite/CSV logging, `compute_outcome`, evaluator daemon logic
- `tests/test_pipeline.py`: watcher dedup and backoff, end-to-end processor, Telegram formatting, health monitor

`pytest.ini` sets `asyncio_mode = auto` and `pythonpath = .`.

## Conventions for future changes
- Python 3.11+, `from __future__ import annotations`, dataclasses, type hints everywhere.
- Keep `safety.py`, `parser.py` and `compute_outcome` pure (no I/O) so they stay unit-testable.
- New external calls must be free/public and go through a client with retries and rate limiting.
- Never log or commit `.env`, cookie values, or the bot token.
