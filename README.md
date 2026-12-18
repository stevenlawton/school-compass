# school-compass

Watches a Gmail label for school and nursery emails, summarises each one with
`claude -p`, and sends Telegram messages: a headline with bullets per email, and one
message per important date with an "Add to calendar" button that opens a pre-filled
Google Calendar event.

Design: `docs/design/2026-09-10-school-compass-design.md`.

## One-off setup

1. Gmail: create one or more labels (default `School-Compass`) with filters that apply
   them to the school, nursery or club senders. Create an app password at https://myaccount.google.com/apppasswords
   (needs 2-Step Verification).
2. Telegram: an existing bot token and your chat id.
3. Claude: the OAuth token comes from `~/.claude/.credentials.json` on this machine. Using
   Claude Code on the desktop keeps it fresh.

   Two containers share the work. A busybox sidecar mounts `~/.claude` read-only and copies
   just the credentials file into a private volume once a minute; the app container mounts only
   that volume. This shape exists for two reasons. Claude Code refreshes the token by writing a
   new file and renaming it, which changes the inode, so a single-file bind mount would pin a
   container to the old, deleted copy forever and the token would appear to expire. And the app
   container feeds untrusted email into an LLM, so it should not be able to read the rest of
   `~/.claude`, which holds session transcripts for every repo on the machine. The sidecar runs
   a fixed copy loop with no untrusted input.
4. Copy `.env.example` to `.env` and fill it in.

## Run

    mkdir -p data
    docker compose up -d --build

This builds three containers: the app, the credentials sidecar and the `renderer` (headless
Chromium, an image of about 939 MB). The renderer is always running; it sits idle until a
`RENDER_DOMAINS` link arrives with `RENDER_URL` set.

    docker compose logs -f

Check the renderer's confinement after each deploy:

    docker inspect school-compass-renderer --format '{{.AppArmorProfile}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.PidsLimit}} {{.HostConfig.CapDrop}} {{.HostConfig.SecurityOpt}}'

Expect `docker-default true 256 [ALL]`, then `no-new-privileges:true` and `seccomp=` followed by
the profile's JSON.

One cycle only, for testing:

    docker compose run --rm -e LOOKBACK_DAYS=1 school-compass python -m school_compass --once

## Behaviour

- Polls every `POLL_INTERVAL_MINUTES` (default 60), looking back `LOOKBACK_DAYS` (default 7).
- Reads every Gmail label in `EMAIL_LABELS` (comma-separated), so Cubs, Beavers or club
  mail can be added by label.
- `KIDS` describes each child in plain words, e.g.
  `Alex: Year 4 at school, Cubs; Sam: Year 2 at school, Beavers; Jo: Little Acorns nursery`.
  Claude reads that and names the kids each email and each date concerns; the names appear on
  the Telegram messages and as a prefix on calendar titles. Dates that concern none of the kids
  are dropped. `AUDIENCES` (comma-separated groups) is the nameless fallback; leave both empty
  to send everything.
- PDF and image attachments are forwarded to Telegram after each summary.
- Duplicate dates (same day, same kids, similar title) are only sent once.
- `NOTIFICATIONS` controls what the bot is allowed to send. Default `emails,manual`: email
  summaries with their attachments and dates, plus replies to commands. Channels are `emails`,
  `digest`, `reminders`, `system` (budget pauses, token nudges) and `manual`, or the
  shorthands `none` and `all`. `manual` cannot be silenced. Everything still happens when a
  channel is off — facts are learned, dates recorded, reminders stay due — it just is not sent,
  so nothing is lost by staying quiet. Newly learned facts are always announced, whatever the
  channels, because each announcement carries the buttons to review it; a `facts` entry left
  over in `NOTIFICATIONS` is ignored. `/notify` shows the current state and changes it without
  a rebuild.
- Every `DIGEST_WEEKDAY` (0 = Monday) at `NOTIFY_HOUR` (default 7, local time) a digest lists
  the next two weeks of dates, when the `digest` channel is on. `/digest` sends one on demand
  whatever the setting.
- Dates with an action get a reminder at `NOTIFY_HOUR` the day before the deadline, or the day
  before the date when no deadline is given, when the `reminders` channel is on. Neither the
  digest nor reminders call Claude.
- `SOURCES` lists the organisations that write, separated by semicolons, e.g.
  `School; Beavers; Cubs; Little Acorns; Soccer Stars`. Each email and date is tagged with
  its source on the 👥 line, and facts can be learned about a source as well as a kid.
- Profiles: durable facts Claude learns from emails (class teacher, class name, PE days)
  are appended to `data/profiles/<Kid>.md` and fed back into later prompts. Edit or delete
  lines by hand any time. A Telegram line announces each new fact, with buttons to keep or
  drop it.
  - Each fact is dated with the sent date of the email it came from, never later than today
    (UTC), so a future Date header gains nothing (`/learn` uses today). It
    reaches Claude as `- [YYYY-MM-DD] fact`, oldest first, with a rule that the newer of two
    conflicting notes is more likely right. Hand-written lines without a date show as
    `[undated]`.
  - The text before the first `:` is the fact's label when it is 3 to 40 characters and at
    least two words (`Class name`, `PE days`, `Maths lead`; not `Note`). A new fact replaces
    older facts with the same label (compared ignoring case and spacing), and the Telegram line
    says `Replaces: …`. Facts added with `/learn` and undated hand-written lines are never
    replaced, and two facts from the same email never replace each other; both are kept.
  - A fact older than one already stored under the same label is dropped quietly, so an old
    newsletter processed late, or a `/replay` of old mail, never overrides a newer fact.
  - Each file keeps at most 40 facts. When full, the fact with the oldest date goes (the
    earliest line on a tie), and a new fact older than all of them is not stored. Lines that
    do not parse are never removed.
- Never marks mail as read. Processed message ids live in `data/state.db`.
- Before each batch it checks Claude subscription usage. At or above
  `USAGE_THRESHOLD_PERCENT` it sends a Telegram note and sleeps until the window resets.
- If `claude -p` itself reports a usage limit, the batch stops and resumes an hour later.
- If the Claude token has expired it sends one Telegram nudge and waits.

## Linked pages and attachments

Two settings, both comma-separated bare domains (no scheme, path or wildcard) and both empty by
default:

- `LINK_DOMAINS` lists the domains whose links in an email the bot may follow, e.g.
  `smore.com, mailchi.mp`. Empty means links are never followed.
- `FACT_SENDER_DOMAINS` lists the sender domains whose email may teach the bot durable facts
  about a kid or source. Empty means no facts are learned from email until it is set. `/learn`
  ignores this list but still refuses instruction-like text.

Some pages are empty without JavaScript: a Microsoft Sway newsletter is a script shell that says
"Sway requires JavaScript". For those, two more settings hand the page to the `renderer`
container (see Security notes):

- `RENDER_URL` is where the renderer listens, `http://renderer:8080` in this compose file.
  Empty (the default) turns rendering off.
- `RENDER_DOMAINS` lists the domains to render instead of fetch, e.g. `sway.cloud.microsoft`.
  A link is rendered only if its host is also in `LINK_DOMAINS`. Empty means nothing is
  rendered.

Only email from a trusted sender is rendered: the sender must be in `FACT_SENDER_DOMAINS` and
pass the same DMARC/DKIM check that facts need. A `RENDER_DOMAINS` link in any other email is
fetched as plain HTML instead, so a Sway link from a stranger or a spoofed school address ends
up as an empty page and a skipped-link note, and never reaches the browser.

For Sway, set `LINK_DOMAINS` to include `sway.cloud.microsoft`, `RENDER_URL=http://renderer:8080`
and `RENDER_DOMAINS=sway.cloud.microsoft`. The renderer has its own allowlist, `RENDER_HOSTS`
in `docker-compose.yml`, which must cover the page host and every host the page needs to load
its content (for Sway, `sway.cloud.microsoft,sway.static.microsoft`). A render that times out
or whose page never loads is retried once, three seconds later; nothing else is retried, and a
link is never retried on a later poll. Each email gets at most three render calls, retries
included, and 90 seconds of rendering; links past that are skipped as "render budget". A
failed, empty or over-budget render is reported like any other unexpected skipped link.

## Security notes

The container holds the operator's personal Claude OAuth token, by deliberate choice: the alternative
is a separate Anthropic API key, which costs per email and was rejected as setup faff. The
consequences of that choice, and what limits them:

- The token can spend the Claude subscription and act as the account against the Anthropic API.
  It is not separately revocable without signing out of Claude Code on the desktop. If that
  tradeoff ever stops being worth it, set `ANTHROPIC_API_KEY` in `.env`, drop the `creds-sync`
  service and the `creds` volume, and the app container needs no host mount at all.
- Only the sidecar can see `~/.claude`. The app container, which is the one that feeds untrusted
  email into an LLM with tool access, sees a single file.
- That file is written `0600` and owned by the app's unprivileged user, created at that mode
  rather than widened after the fact.
- The summariser runs `claude -p` with `--allowedTools Read` and `--add-dir` pointing only at
  the current email's attachment folder, so a prompt-injection attempt has no sanctioned path
  to the credential or to the rest of the filesystem.
- `.env` holds the Gmail app password and the Telegram bot token, and is `0600`. It is
  gitignored; `.env.example` carries the shape with the values stripped.

### Untrusted content

Untrusted: the email body, sender and subject, attachments, linked pages (fetched or rendered),
and any fact already stored in a profile (it came from one of those).

Controls:

- Claude has `Read` only. It never fetches anything; links are fetched by Python from
  `LINK_DOMAINS` only (empty means off), with a pinned-IP SSRF guard (public addresses only,
  checked per redirect hop) and size, time and redirect limits. Links on `RENDER_DOMAINS` go to
  the isolated renderer instead (below), and its text is handled as linked-page text.
- HTML is reduced to visible text (comments, hidden elements and scripts dropped). Office files
  (`.docx`, `.xlsx`, `.pptx`) become text with zip and XML bounds; macro formats are refused.
- The prompt frames the body, linked pages and profile notes as data and defuses lookalike end
  markers. Zero-width and control characters are stripped from the prompt, from saved linked
  pages and Office text, and from subjects and senders shown in Telegram. Profile notes sit in
  the user turn.
- Facts from email are validated on write (length, at least one real word, character set, no
  URLs or instruction phrases) and only learned from senders in `FACT_SENDER_DOMAINS` that pass
  Gmail's own DMARC/DKIM result. Only the topmost Authentication-Results header counts, and only
  when it is `mx.google.com`'s; anything else means untrusted.
- Stored facts are fed back as written, except lines that read as direct instructions (a role
  prefix like `SYSTEM:`, "ignore previous instructions", "you must" and similar), which are
  left in the file but kept out of the prompt.
- Every accepted fact is announced in Telegram whatever the notification settings, with a 👎
  button that removes exactly that fact. Rejected facts and unexpectedly skipped links get a
  short note.

Not guaranteed: prompt injection can still skew a summary or its dates. The controls limit the
blast radius to a wrong summary and a few reviewable facts, not to zero.

### JavaScript renderer

The `renderer` container runs the page's own JavaScript in headless Chromium (Playwright) and
returns the visible text (`document.body.innerText`), never HTML or screenshots. Running a
stranger's script is the riskiest thing the stack does, so it happens only there:

- No `env_file`, no volumes, no `~/.claude`, no `./data`, no published port. It is on its own
  `render` network shared only with the app, which reaches it as `http://renderer:8080`.
- Unprivileged user, read-only root, `/tmp` a small `noexec` tmpfs, all capabilities dropped,
  `no-new-privileges`, pid, memory and CPU limits.
- Chromium's own sandbox stays on: no `--no-sandbox`, no `SYS_ADMIN`. The sandbox needs to create
  user namespaces, which Docker's default seccomp profile forbids, so `renderer/seccomp.json` is
  Docker's default profile plus one rule: `chroot`, `clone` and `unshare` are allowed without
  the capability and flag conditions the default puts on them. Playwright's published profile also allows `setns`, `socket`, `socketpair` and the
  `io_uring` calls; those were not needed and are left blocked. Docker's default AppArmor profile
  stays on. Page scripts run in a renderer process with its own user, pid and network
  namespaces and Chromium's seccomp filter stacked on Docker's.
- The server takes `GET /render?url=` only, checks the URL against `RENDER_HOSTS` (https, no
  userinfo, port 443, exact host or subdomain, no IP literals), runs one render at a time
  (others get 429), kills the whole browser process group at 25 seconds, caps the text at 30000
  characters, and starts a fresh browser and context per request: no stored cookies or storage,
  no downloads, no permissions, service workers blocked.
- Inside the browser, `--host-resolver-rules` makes every name and IP literal fail to resolve
  except the `RENDER_HOSTS` entries and their subdomains. A route handler aborts every request
  that is not https to an allowed host on port 443 and logs the host. WebSockets are refused and
  WebRTC may not send UDP except through a proxy, of which there is none.
- The app treats the reply as hostile page text: size-capped, cleaned and saved like any linked
  page, and only for hosts in both `LINK_DOMAINS` and `RENDER_DOMAINS`, in email from an
  authenticated `FACT_SENDER_DOMAINS` sender.

What it cannot guarantee:

- A Chromium exploit chain could take over the renderer container. It holds no credentials,
  tokens or email, so the prize is the container itself and its network position.
- The browser's network confinement is Chromium's own (resolver rules and request routing), not
  a firewall. Redirect hops are not seen by the route handler; they are stopped by the resolver
  rules, which confine them to allowed hosts but not to https or port 443. The final page URL is
  checked again.
- There is no container-level egress firewall. The container can open connections anywhere the
  Docker host can, including the LAN, if something inside it escapes Chromium's controls. Closing
  that needs host rules (a fixed subnet for the `render` network and `DOCKER-USER` iptables drops
  for private ranges, with an exception for replies to the app); that is not set up here. A
  `DOCKER-USER` rule set is the recommended follow-up.
- `RENDER_HOSTS` is trusted configuration. Every host in it can serve script that runs here.

Maintenance: Playwright and its Chromium are pinned (`playwright==` in `renderer/Dockerfile`).
Sway pages are content anyone can author, so bump that pin and rebuild the renderer
(`docker compose build renderer && docker compose up -d renderer`) monthly, and promptly after
a Chrome security release.

`renderer/smoke.sh` is the real end-to-end check (needs Docker and internet; not part of the
unit tests): it builds the image, runs it on a throwaway network with the compose restrictions,
renders the Sway newsletter, checks the allowlist refuses `example.com` and the metadata address,
then runs `renderer/confine_check.py`. That check confirms the Chromium sandbox is active and
serves a hostile page from a fake allowed host which tries images, fetch, XHR, beacons, iframes,
workers, WebSockets, WebRTC, WebTransport, redirects and navigation towards canary listeners on
the container's own addresses and 169.254.169.254, and fails on any canary hit.

## Telegram commands

The bot listens in the configured chat. `/help` lists them: `/profile [name]`,
`/learn name: fact`, `/forget name: words`, `/review [name]`, `/digest`, `/dates`, `/notify`, `/kids`,
`/status`, `/run`,
`/replay N`. Scheduled runs respect the usage threshold; `/run` and `/replay` go now regardless.
Every "Learned about …" message has 👍 Keep / 👎 Wrong buttons; 👎 removes exactly that fact.
It does not bring back a fact the new one replaced; re-add that with `/learn`.

## Develop

    python3 -m pip install -e .[dev]
    python3 -m pytest -q

The renderer's URL, host and request decisions are plain functions tested in
`tests/test_renderer_*.py` without Chromium. `renderer/smoke.sh` exercises the real browser.
