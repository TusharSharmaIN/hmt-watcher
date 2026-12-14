# HMT watcher

Checks hmtwatches.in every few minutes and sends a Telegram (or email /
WhatsApp) alert when a watch matching your filters comes into stock. Each
watch is alerted once, not on every check while it stays in stock.

Every command is in the `Makefile`. Run `make` to list them.

## How the pieces fit

```
Mac (this folder)  ── make save ──▶  GitHub (private repo, code only)
       │
       └──── make deploy ──▶  Oracle server (code + .env, runs every 3 min)
```

- **Code** lives in git. GitHub is the backup.
- **Secrets** (`.env`) never go to GitHub. The master copy is on your Mac;
  `make deploy` / `make push-env` copy it to the server, and `make pull-env`
  restores it from the server onto a new Mac.
- **State and logs** stay on whichever machine runs the checker.

## Everyday use

```bash
make status          # is it running? next check + recent log
make logs            # live log
make history         # when watches came in / went out of stock
make remote-dump     # what's in stock right now
```

Change filters: edit `.env`, then `make push-env` (applies on the next check).
Change the code: edit, `make save m="what changed"`, `make deploy`.

## First-time setup (already done once)

```bash
make setup                       # Python env + .env from the template
open -t .env                     # Telegram token, chat ID, filters
make test-alert
make dump
git init && git add -A && git commit -m "Initial commit"
# create a PRIVATE empty repo on GitHub, then:
git remote add origin git@github.com:YOUR_USER/hmt-watcher.git
git branch -M main && git push -u origin main
make deploy
```

## Rebuild from scratch (new Mac, or server lost)

```bash
git clone git@github.com:YOUR_USER/hmt-watcher.git && cd hmt-watcher
make pull-env        # if the server still exists; otherwise make setup and refill .env
make setup
make deploy          # onto a new server: make deploy HOST=its-ssh-alias
```

## Filters (in `.env`)

| Setting | Example | Matches |
|---|---|---|
| `GENDER` | `men` or `men,unisex` | Gender on the product page |
| `MOVEMENT` | `automatic,mechanical` | Movement on the product page |
| `COLLECTION` | `kohinoor,janata` | Collection name |
| `WATCH_KEYWORDS` | `pilot,janata` | Words in the watch name |
| `EXCLUDE_KEYWORDS` | `stellar` | Skip names with these words |
| `MIN_PRICE` / `MAX_PRICE` | `0` / `5000` | Price in rupees, 0 = no limit |
| `CHECK_INTERVAL_MINUTES` | `3` | Needs `make deploy` after changing |
| `ALERT_COOLDOWN_HOURS` | `6` | Don't re-alert a watch that sold out and came back within this time |

## Files

| Path | In git | What |
|---|---|---|
| `checker.py` | yes | The checker |
| `Makefile` | yes | All commands |
| `install.sh` | yes | Server installer, run by `make deploy` |
| `.env.example` | yes | Settings template |
| `discover.py` | yes | Site diagnosis, `make discover` |
| `.env` | **no** | Your secrets and filters |
| `state.json`, `logs/` | no | What was seen and alerted; logs |
| `venv/` | no | Python environment |

## If something breaks

- `make remote-dump` finds 0 watches: the site changed. Run `make discover`
  and share `debug/hmt_discovery_report.txt`.
- Alerts stopped: `make status`, then `make remote-test`.
- Don't run `make loop` on the Mac while the server is running, or you'll get
  every alert twice.
