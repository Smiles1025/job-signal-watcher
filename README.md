# job-signal-watcher

A small scheduled watcher that polls public job boards and alerts you only when a **new** posting matches your filters. Python standard library only.

## What it shows

- **Several sources, one shape:** Greenhouse, Lever, Ashby, Rippling, Workday and RSS/Atom are normalized into one record.
- **No duplicate alerts:** postings already reported are remembered in `seen.json`.
- **No silently lost alerts:** state is saved only after notification succeeds.
- **Failure isolation:** one broken board does not stop the others; failures are logged and surfaced.
- **Tested** on Windows and Linux in CI.

## Quick start

Requires Python 3.10+.

```powershell
Copy-Item config.example.json config.json   # then edit; config.json is git-ignored
python watcher.py --dry-run                  # preview, saves no state
python watcher.py                            # alert and remember
.\register_task.ps1 -At 7:00am               # optional: run daily on Windows
```

The first real run reports every current match; later runs report only new ones.

On Linux or macOS, schedule with cron: `0 7 * * * python3 /path/to/watcher.py`

## Configuration

| Key | Meaning |
|---|---|
| `title_pattern` | Case-insensitive regex a title must match |
| `exclude_title_pattern` | Optional regex that rejects a title |
| `location_pattern` | Optional regex for location; postings with no listed location are kept |
| `exclude_location_pattern` | Optional regex that rejects a location. In a `;`-separated list, each place is judged alone |
| `boards` | Sources to poll |

| Board `type` | Fields | Where to find them |
|---|---|---|
| `greenhouse` | `token` | `boards.greenhouse.io/<token>` |
| `lever` | `token` | `jobs.lever.co/<token>` |
| `ashby` | `token` | `jobs.ashbyhq.com/<token>` |
| `rippling` | `token` | `ats.rippling.com/<token>/jobs` |
| `workday` | `tenant`, `host`, `site`, `searches`, `max_pages` | `<tenant>.<host>.myworkdayjobs.com/<site>` |
| `rss` | `url` | Any RSS 2.0 or Atom feed |

Every board also needs a `name`.

## Alerts

Each batch of matches is appended to `matches.md`. On Windows you also get a desktop notification. For email, set these environment variables (use an app password, never your main one):

`SMTP_HOST`, `SMTP_PORT` (default 587, STARTTLS), `SMTP_USER`, `SMTP_PASSWORD`, `ALERT_TO` (defaults to `SMTP_USER`)

## Limitations

- Location filtering is text matching and does not confirm a role is open to a particular country.
- Pay is not filtered; most of these feeds do not provide it consistently.
- Workday results are limited to `max_pages` (20 postings each) per search term.
- The Rippling and Workday endpoints are the ones their public career pages use and may change without notice.

## Tests

```powershell
python -m unittest discover -s tests -t .
```
