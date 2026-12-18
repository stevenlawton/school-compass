# school-compass design

Date: 2026-09-10

## Purpose

School and nursery communications arrive by email and are easy to miss. school-compass is a
single Docker container that watches a Gmail label, summarises each new email with Claude, and
sends the operator a Telegram headline plus one message per important date with an "Add to calendar"
button. Tapping the button opens a pre-filled Google Calendar event form; the operator presses Save.

No Google Cloud project, OAuth consent flow, API key or inbound port is required.

## Constraints

- **LLM via `claude -p`.** Summarisation uses the Claude Code CLI in print mode with a JSON
  schema, authenticated with the OAuth token from the operator's desktop Claude Code credentials file.
  This shares the operator's subscription usage windows, so the bot must never starve interactive use.
- **Hourly polling by default.** Configurable.
- **Send-only Telegram bot.** No callbacks, no long polling. Reuses the existing bot in
  `~/.claude/telegram.env`.
- **No inbox side effects.** Emails are never marked read, moved or labelled by the bot.
- **Python 3, stdlib where practical.** Runs as a non-root user in the container.

## Components

```
poller (main loop)
  ├── budget_gate   – usage endpoint check, wait until reset
  ├── mailbox       – IMAP search + fetch + parse (body, attachments)
  ├── store         – SQLite: processed message ids, sent events
  ├── summariser    – claude -p wrapper, JSON schema, validation
  ├── calendar_link – Google Calendar template URL builder
  └── telegram      – sendMessage with inline URL keyboard
```

Each module has one job and a small interface so it can be tested with fakes.

### poller

Loop forever:

1. Read the Claude token from the mounted credentials file. If absent or past `expiresAt`,
   send one Telegram nudge ("Claude token expired, open Claude Code on the desktop to refresh"),
   sleep for the poll interval, repeat. Send the nudge at most once per expiry.
2. Call `budget_gate.wait_if_needed(token)`.
3. `mailbox.fetch_new(since=now - lookback)` filtered by `store.is_processed`.
4. For each email, oldest first: run `summariser`, then `telegram.send_summary`, then one
   `telegram.send_event` per extracted event, then `store.mark_processed`. A failure on one email
   is logged and that email is retried next cycle; it does not stop the batch.
5. If the summariser reports a rate-limit error, stop the batch, leave remaining emails
   unprocessed, and hand control back to `budget_gate` which waits for the reset.
6. Sleep for the poll interval.

Default poll interval 60 minutes, lookback 7 days. Both are env vars.

### budget_gate

`GET https://api.anthropic.com/api/oauth/usage` with `Authorization: Bearer <token>` and
`anthropic-beta: oauth-2025-04-20`. Response contains `five_hour` and `seven_day`, each with
`utilization` (percent) and `resets_at` (ISO 8601).

If either window's utilisation is at or above `USAGE_THRESHOLD_PERCENT` (default 90), send one
Telegram line ("Pausing: N% of the M window used, resumes at T"), sleep until that window's
`resets_at` plus 60 seconds, then re-check. Send one line on resume.

If the endpoint is unreachable or returns an unexpected shape, log a warning and proceed; the
post-call detection in `summariser` still protects the budget.

### mailbox

Connects to `imap.gmail.com:993` with `EMAIL_USER` and `EMAIL_APP_PASSWORD`. Selects the label
folder `EMAIL_LABEL` (default `school-compass`; Gmail exposes labels as IMAP folders). Searches
`SINCE <date>`. For each UID not already processed, fetches the RFC822 message and parses:

- `message_id` (the `Message-ID` header, falling back to `<folder>:<uid>`), `subject`, `from`,
  `date`
- plain text body; if only HTML is present, strip tags to text
- attachments: PDFs and images saved to a per-email temp directory, with filenames sanitised

The temp directory lives under the data volume and is deleted after the email is processed.

### store

SQLite file at `DATA_DIR/state.db`. Tables:

- `processed(message_id TEXT PRIMARY KEY, processed_at TEXT, subject TEXT)`
- `events(id INTEGER PRIMARY KEY, message_id TEXT, title TEXT, start TEXT, sent_at TEXT)`

`is_processed`, `mark_processed`, `record_event`. Writes are committed per email.

### summariser

Builds a prompt containing sender, subject, date, body text and the list of attachment paths,
and runs:

```
claude -p --output-format json --json-schema <schema> --model $CLAUDE_MODEL \
  --allowedTools "Read" --add-dir <attachment dir> --permission-mode default
```

with `CLAUDE_CODE_OAUTH_TOKEN` set in the subprocess environment and `HOME`/`CLAUDE_CONFIG_DIR`
pointing at a writable directory on the data volume. The system prompt instructs Claude to read
any listed attachments before answering, to write for a busy parent, and to only list dates that
require action or attendance.

Output schema:

```json
{
  "headline": "string, one line",
  "summary": ["string", "..."],           // 2-5 bullets
  "events": [
    {
      "title": "string",
      "date": "YYYY-MM-DD",
      "start_time": "HH:MM or null",
      "end_time": "HH:MM or null",
      "location": "string or null",
      "details": "string, 1-2 sentences",
      "action_required": "string or null"   // e.g. "return slip by Friday"
    }
  ]
}
```

Result handling:

- `is_error` false and structured output present: validate against the schema; reject and raise
  on missing keys or unparsable dates.
- `is_error` true and the error text mentions a usage limit ("hit your limit", "rate limit",
  "usage limit"): raise `RateLimited`, which the poller turns into a budget-gate wait.
- any other error: raise `SummariseFailed` with the text; the poller logs and retries next cycle.

Default `CLAUDE_MODEL` is `sonnet`.

### calendar_link

Builds `https://calendar.google.com/calendar/render?action=TEMPLATE&text=...&dates=...&details=...&location=...&ctz=Europe/London`.

- With start and end times: `dates=YYYYMMDDTHHMMSS/YYYYMMDDTHHMMSS` in local time with `ctz`.
- With a start time only: end is start plus one hour.
- With no time: all-day, `dates=YYYYMMDD/YYYYMMDD+1`.

`details` includes the action required, the email subject and sender. All parameters are
URL-encoded.

### telegram

Two functions over `https://api.telegram.org/bot<token>/sendMessage`:

- `send_summary(headline, bullets, from, subject)`: HTML parse mode, headline bold, bullets
  below, small footer with sender.
- `send_event(event, url)`: title bold, date and time, location, details, action required; an
  inline keyboard with one URL button "Add to calendar".

Also `send_note(text)` used by the poller and budget gate. Messages longer than Telegram's 4096
character cap are truncated with an ellipsis. HTML-special characters in email-derived text are
escaped.

## Configuration

Env file `.env` (not committed; `.env.example` is):

```
EMAIL_USER=
EMAIL_APP_PASSWORD=
EMAIL_LABEL=school-compass
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
CLAUDE_MODEL=sonnet
POLL_INTERVAL_MINUTES=60
LOOKBACK_DAYS=7
USAGE_THRESHOLD_PERCENT=90
TZ=Europe/London
```

Telegram values are copied from `~/.claude/telegram.env`.

## Container

- Base `python:3.12-slim`, plus Node 20 and `@anthropic-ai/claude-code` installed globally.
- Non-root user `compass`, `WORKDIR /app`.
- Volumes: `./data:/data` (SQLite, Claude config dir, attachment temp) and
  `~/.claude/.credentials.json:/creds/credentials.json:ro`.
- `docker-compose.yml` with `restart: unless-stopped`, `env_file: .env`, no ports.
- Entrypoint runs `python -m school_compass`.

## Error handling summary

| Situation | Behaviour |
|---|---|
| IMAP unreachable | log, sleep poll interval, retry |
| Credentials file missing or token expired | one Telegram nudge, sleep, retry |
| Usage window at threshold | Telegram line, sleep until reset, re-check |
| `claude -p` rate limited | stop batch, budget-gate wait, retry email next cycle |
| `claude -p` other failure or bad JSON | log, skip email this cycle, retry next cycle |
| Telegram send fails | log, do not mark processed, retry next cycle |

An email is marked processed only after every message for it has been sent, so a partial send
is repeated rather than lost. Duplicate event messages after a partial send are acceptable.

## Testing

- Unit tests with fixture `.eml` files for `mailbox` parsing (plain, HTML-only, PDF attachment).
- `summariser` tested with a fake subprocess runner returning canned JSON, error, and
  rate-limit outputs.
- `calendar_link` tested for timed, start-only and all-day cases and encoding.
- `store` tested for dedupe and idempotent marking.
- `budget_gate` tested with fake usage responses on both sides of the threshold.
- `telegram` tested for escaping and truncation with a fake HTTP sender.
- One manual end-to-end run against the real label before sign-off, with `LOOKBACK_DAYS=1`.

## Out of scope

- Writing to a calendar directly.
- Replying to or acting on emails.
- Multiple recipients or chats.
- A web UI.
