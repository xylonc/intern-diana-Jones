# intern-diana-jones

A Telegram bot that watches public ATS job boards and pushes fresh internship
alerts to subscribers, filtered by their own keywords. Built for NUS students
hunting Singapore-based internships.

It polls Greenhouse, Lever, and Ashby job boards on a schedule, normalizes every
posting into a common shape, keeps only Singapore intern/short-term roles, and
notifies each user about new roles matching the keywords they registered.

An optional fourth source, **Careers@Gov**, adds Singapore public-service
internships. It is off by default and must be audited and seeded before it is
switched on — see [Careers@Gov](#careersgov-singapore-public-service) below.

---

## How it works

```
   ATS boards                  pipeline                     subscribers
┌───────────────┐      ┌──────────────────────┐      ┌──────────────────┐
│  Greenhouse   │      │  fetch + normalize    │      │  Telegram users  │
│  Lever        │ ───▶ │  → filter (SG/intern) │ ───▶ │  /start          │
│  Ashby        │      │  → dedup → match → send│      │  /keyword ...    │
└───────────────┘      └──────────────────────┘      └──────────────────┘
                                  │
                                  ▼
                            SQLite (jobs, users, notifications)
```

Each ATS has its own quirks (Lever and Ashby expose a structured employment
type; Greenhouse doesn't, so intern roles are detected from the text). Every
source converts its raw JSON into a single `Job` dataclass, so the rest of the
pipeline never knows or cares which board a role came from. Adding a new board
is a config change, not a code change.

### Design decisions worth calling out

- **Send-then-log ordering.** A notification is sent to Telegram *first*, then
  recorded in the `notifications` table. If the process crashes mid-run, the
  worst case is re-sending the in-flight batch — never silently dropping an
  alert. Duplicate sends are bounded; missed sends are not allowed.
- **Idempotent dedup by construction.** Jobs are deduped with
  `INSERT OR IGNORE` on a `UNIQUE(source, external_id)` constraint; notifications
  use a composite primary key `(user_id, job_id)`. A re-processed job or a
  re-attempted notify is a structural no-op, not something the code has to
  remember to guard against.
- **Per-source failure isolation.** One dead or invalid board token can't sink
  the run — each board fetch is wrapped so a failure is logged and skipped while
  the others proceed.
- **Single shared instance.** One process serves all users (users are rows in a
  `users` table keyed by Telegram chat id) rather than one process per user,
  keeping the memory footprint flat on free-tier hosting.

---

## Watched companies

The bot currently watches these boards (verified to resolve as of June 2026).
Coverage is intentionally broad — fintech, dev-tools/infra, AI, and general
SWE — so it's useful across different tracks, not just one.

**Greenhouse:** stripe, adyen, thunes, databricks, datadog, cloudflare, twilio,
gitlab, dropbox, asana, robinhood, coinbase, brex, gusto

**Lever:** nium, spotify

**Ashby:** airwallex, mercury, linear, notion, vercel, ramp, runway, replit,
supabase, posthog

### Two things to know about coverage

**1. Empty digests in mid-year are normal — it's the hiring calendar, not a bug.**
Summer internship cycles for tech open roughly **July–October**, with rolling
admissions (roles get filled as applications arrive, so the first applicants win).
If you run the bot in, say, May–June, most boards will legitimately have zero open
intern roles — the previous cycle has closed and the next hasn't opened. The bot's
value is catching roles *the moment they post* once the cycle opens. Don't judge
it by an off-season run.

**2. This bot only sees Greenhouse / Lever / Ashby boards.** Many of the biggest
Singapore intern hirers — Grab, Sea/Shopee, ByteDance/TikTok, GovTech, Singtel/NCS,
HTX, and the local banks — run their own portals or Workday/SmartRecruiters, which
this bot **cannot read**. For those, apply directly on the company's careers page.
Treat this bot as covering one useful slice of the market, not all of it.

### Adding more companies

Boards are just entries in three env vars (`GREENHOUSE_BOARDS`, `LEVER_COMPANIES`,
`ASHBY_BOARDS`) — no code change. Before adding a slug, verify it with
`verify_boards.py` (see that script's header), which reuses the bot's own source
classes to report whether a slug resolves and currently has Singapore roles. A
board that resolves but has no SG role *right now* is still worth adding — the
location filter will surface a SG role automatically the moment one is posted.

After adding boards, **re-run `python main.py seed`** before the next pipeline
pass, or the new boards' existing backlog will be alerted to every subscriber.

### Harvesting boards at scale (`boards.txt`)

Hand-picking caps the pool at whatever one person thought of. `harvest_boards.py`
instead surveys every board in the public
[LastRound AI ATS Company Directory](https://datahub.io/lastroundai-hiring-data/lastroundai-hiring-data)
(~9.9k Greenhouse / Lever / Ashby slugs, CC BY 4.0) and keeps the ones with **any**
Singapore role, intern or not. A company hiring in SG now is likely to post SG
interns later, and the board pool is shared while keywords stay per-user.

It is read-only. It never touches `jobs.db`, `.env` or crontab, and it calls the raw
public endpoints rather than the Source classes, because those drop non-intern
roles.

```bash
python harvest_boards.py --limit 50      # smoke test
python harvest_boards.py                 # full run, ~10 min at 8 workers
python harvest_boards.py --retry-errors  # re-check rows that timed out / 5xx'd
```

- **Resumable.** Each finished board is appended to `harvest_results.csv`; an
  interrupted run picks up where it stopped.
- **`boards.txt`**: one `ats:slug` per line, only boards with ≥1 SG role, with an
  attribution header.
- **`harvest_report.csv`**: every board with `total_jobs`, `sg_jobs`,
  `sg_intern_jobs` and its error, for manual review.
- **Multi-ATS dedupe.** If one company resolves on two ATSs, only the board with
  more SG roles is kept, because `source` is part of the jobs dedup key and both
  boards would alert the same role. Matching is by normalised company name within
  the directory only. Slugs already in your env vars are checked at load time
  instead (see the `[config] warning` below).

SG match is `\b(singapore|sg)\b` over every listed location (Lever `allLocations`,
Ashby `secondaryLocations`). The pipeline's own gate is stricter: it checks only
the primary location for the substring `singapore`. So a board kept only because
of a secondary location or an "SG" abbreviation is polled but may never alert.
That costs an extra request, not a missed role.

**Loading it.** Set `BOARDS_FILE=boards.txt` in `.env`. Entries are merged with
`GREENHOUSE_BOARDS` / `LEVER_COMPANIES` / `ASHBY_BOARDS` and de-duplicated. When
`BOARDS_FILE` is set, every process logs `[config] boards: greenhouse=N, lever=N,
ashby=N` to stderr, so an empty or missing file is visible in the logs rather
than looking like a quiet market. A missing file and malformed lines are reported
too. When unset, behaviour is exactly the env-only lists. (`.env.example` is
documentation only; only `.env` is read.)

#### Rollout order (do not skip; this is the flood-prevention step)

The new boards' entire current backlog is unseen. If a pipeline tick runs between
"BOARDS_FILE set" and "seed finished", every subscriber gets flooded. A seed over
hundreds of boards takes minutes, so it can easily straddle a `*/15` tick.

1. **Add the cron lock first** (recommended; not applied automatically). This
   makes overlapping pipeline runs skip instead of stacking, which a much larger
   board pool makes likely:
   ```cron
   */15 * * * * flock -n /tmp/intern-pipeline.lock <existing pipeline command>
   ```
2. Copy `boards.txt` to the VM and add `BOARDS_FILE=boards.txt` to `.env`.
3. **Immediately** seed, holding the same lock so no tick can start mid-seed.
   Without `-n`, flock waits for any in-flight tick to finish first:
   ```bash
   flock /tmp/intern-pipeline.lock .venv/bin/python main.py seed
   ```
4. Check the `[config] boards:` line in the seed output and the next
   `pipeline.log`.

> ⚠️ Without step 1, the lock in step 3 protects nothing: an unlocked cron entry
> never looks at it. In that case comment out the pipeline cron line during the
> seed instead.

**Watch the pass duration afterwards.** Sources fetch boards sequentially, and
Greenhouse fetches use `?content=true` (full descriptions). Going from ~40 to
several hundred boards can push one pass towards the 15-minute interval. The
`seed` run is a good benchmark, since it fetches exactly what a pass fetches. If
it's close to 15 minutes, the lock keeps runs from overlapping, but the effective
cadence drops.


## Careers@Gov (Singapore public-service)

Careers@Gov is an **optional, off-by-default** source for Singapore
public-service internships (GovTech, ministries, statutory boards, etc.). It
behaves differently from the ATS boards above in a few deliberate ways:

- **Singapore-native — the location filter is intentionally bypassed.** Unlike
  Greenhouse / Lever / Ashby (worldwide boards that still require `"singapore"`
  in the location), every Careers@Gov role is a Singapore role, and many records
  ship an *empty* `location`. Applying the SG filter would silently drop most of
  them, so the pipeline skips the location check for `source == "careersgov"`
  only. The filter stays fully in force for the other three sources.
- **Only internship-like records are kept.** The public service posts a large
  volume of contract / temporary / fixed-term roles; those are **not** treated
  as internships here. A record is retained only when Careers@Gov's own
  internship employment code (`0005`) is set, its employment type normalises to
  intern/internship, or its *title* contains the whole word "intern"/
  "internship". The description is intentionally **not** scanned — a lecturer or
  manager role can mention supervising interns without being one.
- **Job links are reconstructed per underlying platform.** Each record names the
  ATS the agency actually posted on (`hrp`, `greenhouse`, `workable`, …); the
  bot rebuilds the canonical application URL from the record's identifiers
  (`jobs.careers.gov.sg/...` or `apply.workable.com/j/...`). A record whose link
  can't be built is dropped, because an alert with no application link is
  useless. (This "workable" handling is unrelated to the future Workday source —
  Workable and Workday are different systems.)
- **The data refreshes periodically, not in real time.** The source is a
  published JSON snapshot maintained by OpenGovSG, so new roles appear on that
  file's refresh cadence rather than the instant an agency posts them.

### Enabling Careers@Gov (audit + seed first)

Enabling without seeding would blast **every currently-open** government
internship to every subscriber on the first run. Follow this order:

1. Deploy the code with the source still off:
   ```ini
   CAREERSGOV_ENABLED=false
   ```
2. Audit the live dataset (read-only — never writes the DB or sends messages):
   ```bash
   python verify_careersgov.py
   ```
3. Review the internship count, platform/agency breakdown, and sample links.
4. Turn the source on:
   ```ini
   CAREERSGOV_ENABLED=true
   ```
5. **Seed the current backlog before the first normal run**, so existing open
   roles are recorded as already-seen rather than alerted:
   ```bash
   python main.py seed
   ```
6. Start / restart the scheduled pipeline as usual.

> ⚠️ Do **not** run `python main.py` (a normal pipeline pass) after enabling the
> source but before seeding — that is exactly the flood scenario the seed step
> prevents.


## Workday (banks / fintech)

Workday is an **optional, off-by-default** source covering the large Singapore
banking and fintech employers whose careers sites the ATS boards above can't
read (OCBC, UOB, GXS, Visa, Mastercard, …). Like Careers@Gov it differs from the
ATS boards in deliberate ways:

- **Tenants are triples, not slugs.** Every other source keys on a single token
  (`stripe`, `airwallex`). Workday needs `tenant/dc/site` — read straight off the
  employer's careers URL, `https://<tenant>.<dc>.myworkdayjobs.com/<locale>/<site>`.
  Because a triple doesn't fit a comma-separated env var comfortably, tenants
  live in **`workday.txt`** (one per line, `#` comments allowed); the path is
  overridable with `WORKDAY_TENANTS_FILE`. A malformed line is logged and
  skipped, never fatal.
- **Internship detection is title-only.** `jobPostingInfo.timeType` reads
  **"Full time"** on confirmed internships, so the structured field cannot be
  trusted. Only a whole-word `intern`/`internship` in the *title* qualifies. The
  description is deliberately not scanned, for the same reason as Careers@Gov.
- **Two requests per intern, not one.** The list endpoint returns no description
  and no reliable location, so each intern-titled posting gets a follow-up detail
  fetch. Non-intern postings never cost a second request. Postings already in
  `jobs.db` skip the detail fetch entirely.
- **Singapore normalisation happens in the source, not the pipeline.** Two tests
  are applied and **both** are needed: `country.descriptor == "Singapore"`, and
  `"singapore"` appearing in the location string. UOB roles read
  `'Central Region (City Area)'` with no country name in the location at all and
  are rescued only by the first; one OCBC role has no `country` field at all and
  is rescued only by the second. `pipeline._location_allowed` is untouched — the
  source hands it a location string that already contains "Singapore".
- **`external_id` is `externalPath`.** The opaque `jobPostingInfo.id` is stabler
  but exists only in the detail payload, so it can't key the cache that skips
  that request. The trade-off: editing a requisition's title can change its
  `externalPath` and re-alert the role once — a bounded duplicate, never a missed
  role, consistent with the send-then-log ordering described above.
- **Failure isolation per tenant.** A dead triple logs
  `workday/<tenant>: <ErrorType>` and the other tenants still run; a single
  unreadable posting is skipped without sinking its tenant.

Audit any candidate triple before adding it — `verify_workday.py` is read-only
and never touches the database:

```bash
python verify_workday.py                    # every tenant in workday.txt
python verify_workday.py --tenant ocbc      # one tenant
python verify_workday.py --detail           # dump the detail payload fields
```

### Enabling Workday (audit + seed first)

> ⚠️ **Seeding matters more here than anywhere else.** A Greenhouse board carries
> a few dozen postings; a single Workday tenant carries **1000+** (OCBC 1030, UOB
> 1038 at time of writing). Enabling without seeding would push that entire
> intern backlog to every subscriber at once.

1. Deploy with the source still off:
   ```ini
   WORKDAY_ENABLED=false
   ```
2. Put the tenant triples in `workday.txt`:
   ```
   ocbc/wd102/External
   uobgroup/wd3/UOBExternal
   ```
3. Audit them (read-only — never writes the DB or sends messages):
   ```bash
   python verify_workday.py
   ```
4. Confirm each tenant reports `fetched N of N` (**not** a truncated `N+`) and a
   sane intern count.
5. Turn the source on:
   ```ini
   WORKDAY_ENABLED=true
   ```
6. **Seed the backlog before the first normal run:**
   ```bash
   python main.py seed
   ```
7. Start / restart the scheduled pipeline as usual.


## Database

Four tables (plus a small `meta` key/value table for the Telegram poll cursor
and the health alert cooldown):

- **`jobs`** — the catalogue of seen postings. `UNIQUE(source, external_id)` is
  the dedup key. A `status` column gates the pipeline: rows default to `new`, or
  are written as `seen` for the pre-existing backlog recorded by `seed` — only
  `new` rows are considered for alerts. Per-user "already sent?" state lives in
  the `notifications` table (an anti-join), not here. (`scored` / `notified` /
  `skipped` are permitted by the column's CHECK constraint but reserved for
  future use — the current pipeline never sets them.)
- **`users`** — one row per subscriber: their Telegram `chat_id` and their
  comma-separated keywords.
- **`notifications`** — a join table between users and jobs with a composite
  primary key, which doubles as the per-user send-dedup guard.
- **`runs`** — one row per pipeline pass, recording the funnel
  (`fetched` → `kept` → `inserted` → `notified`) and per-source counts. The row
  is written *before* the work and finalised after, so `finished_at IS NULL`
  means the run started and died — which is what lets the health check tell a
  crash apart from a cron that never fired. Rows older than
  `HEALTH_RETENTION_DAYS` are pruned by the health command.

---

## Setup

### 1. Prerequisites

- Python 3.10+
- A Telegram bot token from [@BotFather](https://t.me/BotFather)

### 2. Install

```bash
git clone <your-repo-url>
cd intern-diana-jones
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Configure

Copy the example env file and fill it in:

```bash
cp .env.example .env
```

```ini
# From @BotFather
TELEGRAM_BOT_TOKEN=123456:ABC-your-token-here

# Comma-separated board tokens/slugs for each ATS (see "Adding boards" below)
GREENHOUSE_BOARDS=stripe,adyen
LEVER_COMPANIES=nium
ASHBY_BOARDS=airwallex

# Where the SQLite file lives
DB_PATH=jobs.db
```

### 4. Seed once, before going live

`seed` records every currently-open role as already-seen, so subscribers only
get alerts for roles that appear *after* setup — not a flood of the entire
existing backlog on first run.

```bash
python main.py seed
```

> **Run `seed` again whenever you add new boards.** New boards' current openings
> have never been seen, so without re-seeding they'd be treated as brand-new and
> blasted to every subscriber on the next run.

### 5. Run

```bash
python main.py          # one pipeline pass: fetch → match → notify
```

---

## Using the bot (for subscribers)

1. Open the bot in Telegram and send `/start` — it replies with usage help.
2. Register your keywords:
   ```
   /keyword intern, backend, python
   ```
   Send `/keyword` again any time to replace your keyword set. Keywords match as
   whole words against each role's title and description, case-insensitively.

You'll then receive alerts for new Singapore intern roles that match.

---

## Deployment (cron)

The bot is designed to run as two separate scheduled jobs, because the
interactive path and the batch path have different latency needs:

| Job | Command | Cadence | Responsibility |
|-----|---------|---------|----------------|
| Registration | `python main.py register` | frequent (e.g. every 1 min) | poll Telegram for `/start` and `/keyword`, reply quickly |
| Pipeline | `python main.py` | infrequent (e.g. every 15–30 min) | fetch every enabled source **except Workday**, match, send alerts |
| Workday | `python main.py workday` | hourly, off-peak minute | fetch Workday tenants only, on their own slower cadence |
| Health digest | `python main.py health` | daily | report the funnel + 24h totals to the admin chat |

`python main.py <source>` runs a **partial pass**: it fetches only the named
source and leaves everything downstream untouched — the same dedup, keyword
matching, notification gating and `runs` row as a full pass. An unrecognised or
disabled name exits non-zero rather than quietly fetching nothing, so a typo'd
cron entry fails loudly instead of looking like a healthy empty run.

**Why Workday is separated.** A Workday tenant carries 1000+ postings and the API
serves 20 per request, so one sweep across four tenants is ~108 requests. On the
15-minute pipeline cadence that would be ~10,000 requests/day against an API with
no published contract. Bank internship postings do not move on a 15-minute
timescale, so Workday runs hourly while the ATS boards keep theirs. Give it a
non-zero minute so it never lands on the same tick as the `*/15` pipeline run.

**`main.py workday` is the only Workday poller.** A bare `python main.py` skips
Workday even when `WORKDAY_ENABLED=true` (`OWN_CADENCE` in `bot/pipeline.py`).
Before that change both cron lines fetched it, so every tenant was swept about
five times an hour. `python main.py seed` still fetches Workday.

> ⚠️ **wd3 tenants (DBS, UOB, GXS, Razer, MUFG, Julius Baer) are behind a
> Cloudflare bot challenge.** As of 26 Nov 2026 they return HTTP 429 with an HTML
> challenge page even on a first, cold request from a fresh IP. That is not a
> rate limit, and pacing or retrying does not clear it. These show up as
> `HTTPError 429 (bot challenge)`. Only wd1 (Mastercard) and wd102 (OCBC)
> currently respond. Getting around the challenge is out of scope; find these
> employers' roles through another channel.

Within a Workday pass:

- Requests to the same Workday datacenter (`wd3.myworkdayjobs.com`, …) are
  spaced `WORKDAY_REQUEST_DELAY` seconds apart (default 1.5). Pacing is per
  datacenter, not per hostname: every tenant has its own subdomain, and the
  429s clustered by datacenter.
- A 429 is retried once after `Retry-After` (capped at 60s, 10s if absent). A
  second 429 fails that tenant **and skips the remaining tenants on the same
  datacenter** for the pass, logged as `workday/<tenant>: HTTPError 429` and
  `workday/<tenant>: skipped (wd3.myworkdayjobs.com rate-limited this pass)` (or `bot-challenged`, see above).
- Paging stops at the reported total, capped at `WORKDAY_MAX_PAGES` (default 100
  pages = 2000 postings). A sweep cut short by that cap is reported as truncated
  and treated as incomplete, so keep the cap above the largest tenant.

At 1.5s per request, a pass is roughly (list pages + detail fetches) × 1.5s, plus
any `Retry-After` waits. The `runs` row's `started_at` / `finished_at` shows the
real figure.

**Critical rule:** only the registration job may poll Telegram for incoming
updates. The Telegram poll cursor (`tg_offset`) has a single-owner contract — if
both jobs polled, they would race on the cursor and silently double-process or
lose registration messages. Keep `_process_registrations` out of the pipeline
entry point.

Example crontab:

```cron
* * * * *    cd /path/to/bot && .venv/bin/python main.py register >> register.log 2>&1
*/15 * * * * cd /path/to/bot && .venv/bin/python main.py >> pipeline.log 2>&1
17 * * * *   cd /path/to/bot && .venv/bin/python main.py workday >> workday.log 2>&1
0 9 * * *    cd /path/to/bot && .venv/bin/python main.py health >> health.log 2>&1
```

The Workday job is at minute 17 on purpose: `*/15` fires at :00/:15/:30/:45, so
an off-grid minute keeps the two out of each other's way on the SQLite lock.

Because these jobs share one SQLite file, set a busy timeout (and optionally WAL
mode) in the connection so a writer waits briefly for the lock instead of
raising `database is locked` on contention.

---

## Health check

Long silences from the bot are ambiguous: it could be working with nothing to
report, or dead. `python main.py health` resolves that by reporting to the admin
chat only (`TELEGRAM_CHAT_ID`), never to subscribers:

```
🩺 intern-bot health

Last run: 30/07 13:39 (14 min ago) ✅
Runs in 24h: 48 · unfinished: 0

Last run: fetched 62 → kept 56 → new 2 → notified 3
Per source (fetched→kept): ashby 0→0 · careersgov 56→56 · greenhouse 6→0 · lever 0→0

24h totals: fetched 2976 · new 17 · notified 22
Subscribers: 3
```

Reading the funnel:

| Stage | Meaning |
|-------|---------|
| `fetched` | returned by the sources, after their own intern filters |
| `kept` | survived the Singapore location gate |
| `new` | genuinely new postings (the rest were already known) |
| `notified` | alert rows written this pass |

`fetched→kept` per source is what makes a dead board visible. The worldwide ATS
boards routinely keep 0 (few Singapore roles), so only the *fetched* number
distinguishes "nothing in SG today" from "the slug is broken".

It reads recorded history from `runs` and never re-fetches the boards — a live
probe would report "sources OK" even if the pipeline cron had been dead for a
week. It also never calls `getUpdates`, keeping the `tg_offset` single-owner
contract intact.

It runs once a day and always sends, so the message itself is the proof of life.
Any of these problems is listed at the top of the report, above the numbers:

- no completed run in `HEALTH_STALE_HOURS` (default 3)
- runs started but never finished
- a source reported a fetch error
- a source fetched 0 after producing results earlier in the day
- an enabled source has no completed pass within its threshold
  (`HEALTH_SOURCE_STALE_HOURS`, default 1h; Workday `HEALTH_WORKDAY_STALE_HOURS`,
  default 3h). This catches a cron line that stopped firing, or `flock -n`
  skipping every tick, neither of which writes a `runs` row.

Source errors, empty sweeps and truncation are judged on **each source's latest
pass**, not only the last run. Workday runs on its own hourly cron, so the last
run before the digest is almost never a Workday run. Per-source lines taken from
an earlier run show their age, e.g. `workday:ocbc 1242→0→0 (40 min ago)`.

Tunables (all optional, with defaults): `HEALTH_STALE_HOURS`,
`HEALTH_SOURCE_STALE_HOURS`, `HEALTH_WORKDAY_STALE_HOURS`,
`HEALTH_RETENTION_DAYS`, `HEALTH_TZ_OFFSET_HOURS` (default 8 — timestamps are
stored UTC and shifted for display). If `TELEGRAM_CHAT_ID` is unset the report
prints to stdout instead of sending, which is what the cron log captures.

> Note: with one report a day, you learn about a breakage up to 24h after it
> happens. If that's too slow later, add a second cron running the same command
> more often — but gate it on `anomalies()` being non-empty and add a repeat
> suppression window first, or a bot that dies overnight will send you one
> message per check.

> ⚠️ **This is not a true dead-man's switch.** Every cron runs on the same box,
> so if the VPS or its network dies, no health message arrives either. The
> *absence* of the daily digest is then the only signal, and you have to notice
> it. A real watchdog needs an off-box pinger (healthchecks.io, UptimeRobot)
> that the pipeline calls on success.

---

## Adding boards

The bot reads boards from three env vars: `GREENHOUSE_BOARDS`,
`LEVER_COMPANIES`, `ASHBY_BOARDS`. Adding a company means adding its board
slug/token to the right list — no code changes.

**Verify a slug before adding it.** A wrong slug won't crash anything (failures
are isolated and skipped), but it'll silently contribute nothing. Test the
public endpoint first:

| ATS | Verification URL | Good response |
|-----|------------------|---------------|
| Greenhouse | `https://boards-api.greenhouse.io/v1/boards/<slug>/jobs` | `200` + JSON with `jobs` |
| Lever | `https://api.lever.co/v0/postings/<slug>?mode=json` | JSON array |
| Ashby | `https://api.ashbyhq.com/posting-api/job-board/<slug>` | `{"jobs": [...]}` |

After adding boards, re-run `python main.py seed` before the next pipeline pass.

> Note: many companies use ATSs this bot doesn't read (Workday, SmartRecruiters,
> bespoke portals). Only Greenhouse / Lever / Ashby boards are supported.

---

## Project layout

```
bot/
  config.py            # env-driven configuration (board lists, token, db path)
  db.py                # SQLite schema + connection
  pipeline.py          # orchestration: fetch → dedup → match → notify
  scoring.py           # keyword matching (whole-word, regex-safe)
  telegram.py          # send messages / poll updates
  sources/
    base.py            # Job dataclass + Source ABC + intern-type helper
    greenhouse.py
    lever.py
    ashby.py
    careersgov.py      # Careers@Gov snapshot (optional; SG public-service interns)
main.py                # entry points: run pipeline / register / seed
verify_boards.py       # audit candidate Greenhouse/Lever/Ashby slugs (read-only)
harvest_boards.py      # build boards.txt from a public ATS directory (read-only)
verify_careersgov.py   # audit the Careers@Gov dataset (read-only)
requirements.txt
.env.example
```

---

## Roadmap / non-goals

- **Built — Workday source.** Shipped as an optional, off-by-default source; see
  [Workday](#workday-banks--fintech) above. It is a separate thing from the
  Careers@Gov "workable" links (Workable ≠ Workday). Everything originally
  planned for it is in place: one reusable `WorkdaySource` (not one class per
  company), tenant triples in `workday.txt`, title-based internship detection,
  source-specific Singapore location normalisation, and per-tenant failure
  isolation.
- **Non-goal:** AI/LLM scoring lives in a *separate* downstream agent that reads
  this bot's SQLite `jobs` table — it is deliberately not embedded here. This bot
  stays keyword-only and deterministic.
- **Non-goal:** auto-applying, in-bot JD chat, multi-region support.
