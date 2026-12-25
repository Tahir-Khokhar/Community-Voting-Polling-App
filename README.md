# Community Voting & Polling App

A Django + HTMX polling application with live vote counts, single-choice and
ranked (Borda) voting, anonymous and authenticated modes, poll expiry,
owner-controlled result freezing, an iframe-embeddable widget, QR-code sharing,
a strict Content Security Policy, and race-safe vote counting.

Built with **class-based views throughout**, a dark **"premium 3D"** theme
(Tailwind utility classes + a custom `premium3d.css`, an animated Three.js
voting sphere on the home page, Inter/Sora typefaces), signed anonymous voter
tokens, and a single write path (`Poll.cast_vote()`) guarded by database
transactions and unique constraints.

---

## Contents

1. [Project overview](#project-overview)
2. [Main features](#main-features)
3. [Technologies used](#technologies-used)
4. [Architecture overview](#architecture-overview)
5. [Database schema](#database-schema)
6. [Installation](#installation)
7. [Environment variables](#environment-variables)
8. [Database migration instructions](#database-migration-instructions)
9. [Development instructions](#development-instructions)
10. [Testing](#testing)
11. [Production deployment](#production-deployment)
12. [Security considerations](#security-considerations)
13. [Key concepts & distinctions](#key-concepts--distinctions)
14. [URL routes](#url-routes)
15. [Known limitations](#known-limitations)

---

## Project overview

The application is a community polling tool: a visitor opens the home page,
creates a poll with a handful of choices, and shares a short slug-based URL.
Voters pick an option (single polls) or rank every option (ranked polls); the
results render as animated percentage bars that refresh themselves every few
seconds without a full page reload. Voting is one-vote-per-identity, enforced
at the database level — by a unique constraint per authenticated user, or by a
signed anonymous token per browser for unauthenticated polls.

---

## Main features

- Create polls with an inline choice formset (single-choice or ranked).
- Single-choice voting and ranked-choice voting scored by **Borda count**.
- Anonymous voting (signed, tamper-proof per-browser token) **and** authenticated voting.
- Account registration (auto sign-in on success), login, password change, and email-based password reset.
- Live vote-count updates via HTMX (configurable poll interval).
- Poll expiry (voting closes at a set time) and owner-controlled result freezing (results hidden while voting stays open).
- Unique slug-based poll URLs (`django-autoslug`).
- QR-code sharing of the poll URL.
- An iframe-embeddable widget with a deliberately scoped embedding policy.
- A strict Content Security Policy with per-request nonces for inline scripts; Tailwind and HTMX are served same-origin (compiled stylesheet + vendored 1.9.12 build).
- Race-safe vote counting: `transaction.atomic()` + `select_for_update()` on the Poll and Choice rows, plus database-level unique constraints.
- A lightweight, dependency-free vote-attempt throttle (abuse brake) plus a
  per-IP cap on successful anonymous ballots (3 per rolling 24h per poll) that
  stores only a short-lived, keyed digest of the client address — never the
  raw IP.
- A management command that seeds demo data idempotently.
- An automated test suite (unit tests on SQLite + a PostgreSQL-gated concurrency test).

---

## Technologies used

| Layer | Technology | Role |
| --- | --- | --- |
| Language | Python 3.12 | All server-side logic |
| Web framework | Django 6.1.3 | ORM, class-based views, templates, auth, admin, signing, middleware |
| Frontend interactivity | HTMX 1.9.12 (vendored) | Live result polling and form submission via partial swaps |
| Styling | Tailwind CSS 3.4 (compiled locally) | Utility-first styling with a custom brand/ink palette |
| Typeface | Inter (Google Fonts) | Body and heading font |
| Database | SQLite (dev) / PostgreSQL (prod) | SQLite is zero-config; PostgreSQL is the verified production backend |
| Slug generation | django-autoslug 1.9.9 | `AutoSlugField` for unique readable poll URLs |
| QR codes | qrcode 8.2 + Pillow 11.3.0 | Generate the share-URL QR PNG |

Only four packages beyond the standard library are required (see
`requirements.txt`); all are pinned to exact versions.

---

## Architecture overview

The project is a single Django project package (`config/`) with one application
(`polls/`). Rendering uses Django Templates + HTMX — there is no SPA framework,
and the only build step is the optional Tailwind stylesheet compile
(`npm run build:css`; the compiled output is committed). Every page is a
class-based view, and all vote writes funnel through a single service-level
method, `Poll.cast_vote()`, so the transactional counter update lives in
exactly one place rather than being duplicated across views.

**Request flow.** A `GET /<slug>/` renders either the vote form partial or the
results partial inside a `#poll-interactive` container. Submitting the vote form
does an `hx-post` to `/<slug>/vote/`, which calls `Poll.cast_vote()` and returns
the results partial. The results partial carries `hx-trigger="every 3s"` pointed
at `/<slug>/results/`, so HTMX re-fetches the bars without a full page reload.

**Security middleware.** A custom `ContentSecurityPolicyMiddleware` runs last
in the stack, builds the CSP header from the `CSP_*` tuples in `settings.py`,
generates a per-request nonce for inline scripts, and sets the related security
headers. Views can override individual directives per-response via
`response.csp_overrides` — the widget view uses this to allow framing.

---

## Database schema

Four models back the application. Denormalised counters
(`Choice.vote_count`, `Choice.borda_score`) are updated inside the same
transaction that inserts the ballot, so they are never out of sync with the
ballot rows.

### Poll
A single poll question. Fields: `title`, `description`, `slug` (unique
`AutoSlugField`), `poll_type` (single/ranked), `voting_mode`
(anonymous/authenticated), `created_by` (FK → User, `on_delete=SET_NULL`),
`created_at`, `expires_at` (nullable), `results_frozen` (bool). Indexed on
`expires_at`. Methods: `is_expired`, `is_ranked`, `requires_auth`,
`results_visible(user)`, `has_voted(user, token)`, `cast_vote(...)`.

### Choice
One option on a poll. FK → Poll (`on_delete=CASCADE`). Fields: `text`, `order`,
`vote_count`, `borda_score`. Ordered by `(order, id)`. A case-insensitive
unique constraint (`unique_choice_text_per_poll_ci`, on `Lower("text")` + poll)
prevents duplicate choice text within a poll — "Yes" and "yes" cannot both
exist. `vote_count` / `borda_score` are denormalised counters maintained by
`cast_vote()`; `Poll.recount()` can rebuild them from the `Vote` rows.

### Ballot
One voter's submission on a poll. FK → Poll (`on_delete=CASCADE`) and, on
authenticated polls only, → User (`on_delete=SET_NULL` — deleting a user keeps
their ballot so the stored counters stay consistent with the `Vote` rows).
**Anonymous ballots never store an account**: the signed voter token is the
sole identity there, even when the voter happens to be logged in — a
regression test posts a logged-in vote on an anonymous poll and asserts the
stored ballot has `user=None`, and migration `0005_anonymous_ballot_privacy`
scrubbed any account links recorded before the fix. `voter_token` stores the
16-char anonymous voter id (not the full signed blob — see
[Key concepts](#key-concepts--distinctions)); `client_ip_hash` stores a keyed,
window-rotated digest of the voter's address on anonymous ballots — never the
raw address (per-IP ballot cap — see
[Security considerations](#security-considerations)). Two **partial** unique
constraints enforce one ballot per identity:

- `unique_ballot_per_user` — `unique(poll, user) where user is not null`
- `unique_ballot_per_token` — `unique(poll, voter_token) where voter_token != ""`

### Vote
One ranked row inside a ballot (one per choice for ranked polls; one row for
single polls). FK → Ballot and → Choice (`on_delete=CASCADE`), `rank` (nullable
for single polls). Unique constraint `unique_vote_per_ballot_choice` prevents a
duplicate choice within a ballot, and a `CheckConstraint` (`rank is null or
rank >= 1`) guards the rank range at the database level.

---

## Installation

There are no run scripts in the repository — start it manually (three
commands). Local development must set `DJANGO_DEBUG=True` (production fails
safe to `DEBUG=False`; see [Environment variables](#environment-variables)).

**Linux / macOS:**

```bash
cd Community-Voting-Polling-App
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DJANGO_DEBUG=True
python manage.py migrate          # creates db.sqlite3 + all tables
python manage.py seed_polls       # optional: demo user + 5 sample polls
python manage.py runserver
```

**Windows (cmd):**

```bat
cd Community-Voting-Polling-App
python -m venv .venv && .venv\Scripts\activate
pip install -r requirements.txt
set DJANGO_DEBUG=True
python manage.py migrate
python manage.py seed_polls
python manage.py runserver
```

Then open <http://127.0.0.1:8000/>.

> If you ever delete `db.sqlite3`, run `migrate` again before `runserver`.

**Demo account** (created by `seed_polls`): `demo` / `demo1234` (staff +
superuser; also reaches `/admin/`). Anonymous polls can be voted on without an
account. `seed_polls` refuses to run when `DEBUG` is off — the demo superuser
has known credentials and must never exist in production.

---

## Environment variables

All configuration is environment-driven. The app reads `os.environ` directly —
**there is no `.env` file loader** (no `python-dotenv` dependency), so set the
variables in your shell, your process manager, or your container environment.
Defaults are dev-friendly, but the app **fails safe in production**: `DEBUG`
defaults to `False`, and without `DJANGO_SECRET_KEY` while `DEBUG` is off the
server **refuses to start** (password-reset and voter tokens are signed with
that key — a committed fallback would be forgeable). The same fail-fast
standard covers the database, cache and email backend: with `DEBUG` off the
app refuses to boot unless PostgreSQL is explicitly configured, a shared
(non-process-local) cache is selected, and an email backend is set — so a
deployment can never silently run on SQLite, per-worker throttle counters, or
console-only password-reset mail. Summary:

| Variable | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SECRET_KEY` | dev fallback while `DEBUG=True`; **required when `DEBUG` is off** | ≥50 chars, high-entropy. Server refuses to start without it in production. |
| `DJANGO_DEBUG` | `False` | Set `True` for local dev. `False` (default) enables HSTS, HTTPS redirect, Secure cookies. |
| `DJANGO_ALLOWED_HOSTS` | `localhost,127.0.0.1,0.0.0.0` | Comma-separated; avoid `*`. |
| `DJANGO_DB_ENGINE` | unset → SQLite (dev only) | **Required in production** — startup is refused without it. Set to `django.db.backends.postgresql` for prod. |
| `DJANGO_DB_NAME/USER/PASSWORD/HOST/PORT` | — | PostgreSQL credentials. |
| `DJANGO_CACHE_BACKEND` | `LocMemCache` (dev only) | **Required in production** — startup is refused with a process-local cache. Shared backend (Redis/memcached) for the throttle. |
| `DJANGO_CACHE_LOCATION` | `polls-throttle-v1` | Cache address. |
| `DJANGO_EMAIL_BACKEND` | console (dev only) | **Required in production** — startup is refused without an explicit choice. `...smtp.EmailBackend` for password-reset mail. |
| `DJANGO_EMAIL_HOST/PORT/USER/PASSWORD/USE_TLS` | — | SMTP config. |
| `DJANGO_DEFAULT_FROM_EMAIL` | `noreply@localhost` | From address. |
| `DJANGO_TRUSTED_PROXY_DEPTH` | `0` | Number of trusted reverse proxies in front of Django. `0` (default) trusts only `REMOTE_ADDR` — correct for direct connections / dev. Set to your proxy count in production (e.g. `1` behind nginx). |
| `DJANGO_TRUSTED_PROXY_HEADER` | `HTTP_X_FORWARDED_FOR` | META key carrying the client address chain. `HTTP_X_REAL_IP` (nginx single-address header) also works with depth `1`. |

---

## Database migration instructions

```bash
python manage.py migrate          # apply all migrations
python manage.py makemigrations   # only if you changed models
python manage.py showmigrations   # inspect state
```

Migrations are versioned and reversible. `0003` adds the `CheckConstraint` on
`Vote.rank`; `0004` (`integrity_guards`) switches `Ballot.user` to `SET_NULL`,
adds `Ballot.client_ip`, and replaces the exact-case choice-uniqueness
constraint with the case-insensitive one; `0005`
(`anonymous_ballot_privacy`) scrubs any account recorded on anonymous-poll
ballots; `0006` (`anonymize_ballot_client_ip`) converts the raw client
addresses recorded by earlier versions into the keyed, window-rotated
digest `Ballot.client_ip_hash` and drops the raw column — an irreversible
upgrade by design (raw addresses cannot be recovered from digests). Never
edit the database manually to bypass a migration.

---

## Development instructions

```bash
pip install -r requirements.txt
export DJANGO_DEBUG=True           # local dev (production default is False)
python manage.py migrate
python manage.py seed_polls        # optional: demo data (refuses when DEBUG off)
python manage.py runserver         # http://127.0.0.1:8000
```

The dev settings use SQLite and the committed compiled Tailwind stylesheet
(`static/css/tailwind.min.css`) — there is no runtime CSS CDN. With
`DJANGO_DEBUG=True` the voter cookie is **not** marked `Secure` (so it sets
over plain HTTP). `script-src` is `'self'` + a per-request nonce in every
mode — dev included: every inline script carries `nonce="{{ csp_nonce }}"`,
so `'unsafe-inline'` is never listed (a nonce-less inline script is blocked
in dev too, which the test suite pins). `style-src` likewise has no
`'unsafe-inline'` in either mode: Tailwind is compiled locally and no template
ships an inline style attribute. With `DJANGO_DEBUG` unset the app fails safe
(`DEBUG=False`): secure cookies and HTTPS redirect switch on, and seeding is
refused.

When you add or change Tailwind classes in templates or JS, rebuild the
stylesheet and commit it (Node is only needed for this step):

```bash
npm install
npm run build:css     # rebuilds static/css/tailwind.min.css from tailwind.src.css
```

---

## Testing

The suite lives in `polls/tests.py` (core), `polls/test_config_guards.py`
(production-configuration-guard and static-asset-URL regressions),
`polls/test_anonymous_ballot_privacy.py` (anonymous-ballot privacy and
client-IP anonymization contracts), `polls/test_csp_vendored_assets.py`
(vendored-asset URLs, no inline styles, tightened-CSP headers),
`polls/test_choice_bulk_delete_guard.py` (the admin bulk-delete guard on
voted polls), `polls/test_admin_record_add_guards.py` (ballots and vote rows
are operational records: the admin offers no add form, and the poll
changelist's Ballots column renders from one annotated aggregate),
`polls/test_vote_option_markup.py` (the vote-option highlight hook), and
`polls/test_no_leaked_template_syntax.py` (no raw template syntax on ANY
rendered page — both vote-form branches, error re-renders, voted/frozen
states); all are discovered by `manage.py test polls`.

```bash
python manage.py test polls        # run everything against SQLite
python manage.py test polls -v 2   # verbose, per-test output
```

Coverage: poll status, single-choice and ranked voting (incl. Borda scoring),
authenticated polls, race safety, token signing, the template tags, the full
HTTP view flow, anonymous cookie flags, CSP headers + nonce, frame
restrictions, freeze authorization (IDOR), the N+1 query-count invariant, the
throttle, counter integrity (user-deletion survival, `recount` repair, admin
locks, the `recount_poll` command), the per-IP ballot cap, regression guards
for voting-mode-aware `has_voted()` (anonymous voters are recognised by token,
never by account) and for anonymous-ballot privacy (`AnonymousBallotPrivacyTests`:
a logged-in vote on an anonymous poll stores no account, the same token still
blocks a second ballot, and migration `0005` scrubs legacy links), for client-IP
anonymization (`AnonymousIpAnonymizationTests`: ballots store only the keyed,
window-rotated digest — never the raw address — the digest is keyed by
`SECRET_KEY`, rotates per 24h window, the cap still counts ballots cast in the
previous window, and migration `0006` converts legacy raw addresses to the
digest of their own window), and
trusted-proxy client-IP resolution (spoof attempts,
short/garbage chains fall back to `REMOTE_ADDR`), the production configuration
guard (`_production_config_problems`: SQLite/cache/email branches), and
server-absolute static asset URLs on nested routes, a regression guard
against leaking template syntax (`{# … #}` comment spans only work on a
single line — a multi-line one used to leak raw text into rendered pages,
and inside the share page's `<script>` it was a JS syntax error that
disabled its copy buttons; every public surface is now guarded), and the
admin record guards above.

### PostgreSQL

Real concurrent-writer behaviour can only be exercised on PostgreSQL — SQLite
raises `SQLITE_LOCKED` on concurrent writes to the same table (and the busy
timeout does not retry table-level locks), so the threaded concurrency test
(`ConcurrentVoteTests`) is **skipped on SQLite and runs only under PostgreSQL**.
The race *logic* itself is covered on every backend by `RaceSafetyTests`.

To run the suite (including the concurrency test) against PostgreSQL:

```bash
pip install psycopg[binary]
export DJANGO_DB_ENGINE=django.db.backends.postgresql
export DJANGO_DB_NAME=polls_test  DJANGO_DB_USER=...  DJANGO_DB_PASSWORD=...
python manage.py test polls
```

`select_for_update()` is a no-op on SQLite (its database-level write lock
already serialises writers) and takes real row locks on PostgreSQL. **Do not
treat SQLite test passes as proof of PostgreSQL row-lock behaviour** — run the
Postgres path above. MySQL is **not** a verified production backend.

---

## Production deployment

1. **Environment.** Set a strong `DJANGO_SECRET_KEY` and `DJANGO_ALLOWED_HOSTS`
   to the real hostnames. `DEBUG` defaults to `False` — with it off, the app
   enables HSTS (30 days), HTTPS redirect, Secure session / CSRF / voter
   cookies, content-type nosniff, and the strict referrer policy automatically.
   A deploy that forgot a variable fails safe instead of degrading silently:
   the server **refuses to start** when `DJANGO_SECRET_KEY` is missing, when
   the database is not explicitly PostgreSQL, when the cache is process-local,
   or when no email backend is configured — each error lists the exact env
   variables to set.
2. **Database.** Install the PostgreSQL driver first: `pip install
   psycopg[binary]`. It is deliberately not in `requirements.txt`, which
   targets the zero-config SQLite dev setup — skipping this step makes
   `migrate` fail with "Error loading psycopg module". Then point
   `DJANGO_DB_*` at PostgreSQL. The startup guard enforces this step: with
   `DEBUG` off, an unset `DJANGO_DB_ENGINE` (SQLite fallback) or a
   non-PostgreSQL engine aborts boot with the fix in the message. SQLite
   is dev-only: it loses data on restart in ephemeral containers and fails
   under concurrent writes.
3. **Cache.** Set `DJANGO_CACHE_BACKEND` to a shared backend so the
   vote-attempt throttle is consistent across workers — e.g.
   `django_redis.cache.RedisCache` (`pip install django-redis`) with
   `DJANGO_CACHE_LOCATION=redis://host:6379/1`, or
   `django.core.cache.backends.memcached.PyMemcacheCache` (`pip install
   pymemcache`) with `DJANGO_CACHE_LOCATION=host:11211`. The startup guard
   refuses to boot with `LocMemCache` when `DEBUG` is off: each worker would
   keep a separate counter and the per-IP brake would under-count.
4. **Reverse proxy.** Configure your proxy to pass the client address
   (`X-Forwarded-For` + `X-Real-IP` in nginx; most load balancers set
   `X-Forwarded-For` by default), then tell Django how many trusted proxies
   sit in front of it: `DJANGO_TRUSTED_PROXY_DEPTH=1` for a single nginx /
   Caddy / cloud-LB hop (use `2` for a CDN in front of your LB). Without
   this, `REMOTE_ADDR` is the proxy's address and every visitor shares one
   IP, so the per-IP throttle and anonymous-ballot cap lump all visitors
   together — or trip for an entire office NAT. The client address is read
   from the entry `depth` places from the right of the chain, which a client
   cannot forge; anything missing or malformed falls back to `REMOTE_ADDR`.
   Count only proxies you control — a depth higher than the real chain
   would trust client-injected entries.
5. **Static files.** `python manage.py collectstatic` and serve `STATIC_ROOT`
   from your web server / CDN.
6. **WSGI/ASGI server.** Run under `gunicorn` (or `uvicorn`/`daphne` if you add
   ASGI): `gunicorn config.wsgi:application`.
7. **Tailwind (already done).** The Play CDN is gone: the compiled
   stylesheet is committed at `static/css/tailwind.min.css` and served from
   `STATICFILES_DIRS`, so `CSP_STYLE_SRC` keeps no `'unsafe-inline'`. If you
   change Tailwind classes, rebuild: `npm install && npm run build:css`
   (config in `tailwind.config.js`, source in `static/css/tailwind.src.css`).
8. **Verify.** `python manage.py check --deploy` reports **0 issues** when run
   with a strong key and `DEBUG=False`.

---

## Security considerations

- **One write path.** All votes go through `Poll.cast_vote()`, which opens
  `transaction.atomic()`, locks the Poll row with `select_for_update()` (so
  state checks — expiry, auth, already-voted — are consistent with the writes),
  locks the affected Choice rows, then inserts the ballot and updates counters.
  The `IntegrityError` from a concurrent duplicate is translated into the
  `AlreadyVoted` domain error, never a 500.
- **Database-enforced uniqueness.** Partial unique constraints guarantee one
  ballot per `(poll, user)` and per `(poll, voter_token)` regardless of the
  application code path.
- **Signed anonymous tokens.** Tokens are `{poll_id}:{random_16_hex}` signed
  with `django.core.signing.TimestampSigner` (`SECRET_KEY`-keyed, with a
  `max_age`). The cookie is HttpOnly, SameSite=Lax, and Secure in production.
  Its lifetime is capped at the token's `max_age` so the cookie can never
  outlive the signed token inside it. Tokens expire after 7 days
  (`ANON_TOKEN_MAX_AGE`): this is deliberate *time-limited browser identity*,
  not proof of personhood — after expiry a returning visitor is minted a
  fresh token and may vote again on a long-running poll. Where a strict
  one-vote-per-person guarantee is required, use the authenticated voting
  mode (identity = account, enforced by the database constraint). The
  limitation is surfaced where voters see it: the create-poll help text and
  the notice above every anonymous vote form.
- **Cookie flags.** Voter cookie: HttpOnly, SameSite=Lax, Secure when
  `DEBUG=False`. Session and CSRF cookies are Secure when `DEBUG=False`.
- **CSP.** A strict baseline (`default-src 'self'`, `frame-ancestors 'none'`,
  `base-uri 'none'`, `form-action 'self'`). Inline scripts run by per-request
  nonce; `'unsafe-inline'` is never listed for `script-src` — in dev or
  production — and `style-src` never lists it at
  all. Every asset is same-origin: Tailwind is compiled locally
  (`static/css/tailwind.min.css`, rebuilt via `npm run build:css`) and HTMX is
  vendored at `static/vendor/htmx.min.js` — the exact 1.9.12 build the old CDN
  `integrity` hash pinned, verified byte-for-byte. No template ships an inline
  style attribute (result-bar widths use the generated `.pct-N` utilities), and
  a regression test fails on any page that re-introduces one or references a
  CDN asset. The only remaining third-party hosts are Google Fonts for the
  webfont stylesheet/files. The widget view is the sole page that relaxes
  `frame-ancestors`.
- **Framing.** Every normal page sends `X-Frame-Options: DENY` and
  `frame-ancestors 'none'`. The widget is `xframe_options_exempt` and emits
  `frame-ancestors *` so it can be embedded; this is a deliberate, documented
  policy, not a wildcard applied globally.
- **Authorization.** `FreezeToggleView` requires login and checks
  `request.user == poll.created_by or request.user.is_superuser` server-side;
  poll creation requires login. User IDs and ownership are never trusted from
  the browser. Sign-up runs Django's password validators (minimum length,
  common-password, all-numeric) server-side before any account is created,
  and enforces a unique, case-insensitive email address — one account per
  address, so password-reset mail can only ever reach one account.
- **Throttle.** A per-IP+poll vote-attempt limiter (Django cache) brakes
  scripted abuse of the vote endpoint. It is an abuse brake, not a security
  boundary. The client address comes from `polls.throttling.client_ip()`:
  `REMOTE_ADDR` (unspoofable) unless `DJANGO_TRUSTED_PROXY_DEPTH` is set,
  in which case only the chain entries trusted proxies appended are
  consulted, with a fail-closed `REMOTE_ADDR` fallback — client-supplied
  `X-Forwarded-For` entries are never trusted on a direct connection.
- **Per-IP ballot cap.** Successful anonymous ballots from a single IP on one
  poll are capped at `ANON_IP_BALLOT_LIMIT_PER_DAY` (default 3) per rolling 24h
  window, enforced inside `cast_vote()`. This closes the cookie-less bypass
  where every request mints a fresh token and records a ballot. Authenticated
  polls are not affected. The cap never stores the raw address: ballots carry
  only a keyed, window-rotated digest of it (see the IP retention policy
  below),
  and the lookup compares the current and previous digest windows — a rolling
  24h window spans at most two, so the count stays exact across window
  boundaries.
- **Anonymous ballot privacy.** On an anonymous poll the ballot identity is
  the signed voter token alone: `cast_vote()` stores `user = NULL` even when
  the request comes from a logged-in account, and the Django admin's Ballot
  page shows only the `anon:<token>` identity for those ballots (accounts are
  named on authenticated polls only, where the account is the deliberate
  voting identity). A regression suite posts a signed-in vote on an anonymous
  poll and asserts the stored ballot has no account; migration
  `0005_anonymous_ballot_privacy` scrubbed any account links recorded under
  the earlier behaviour. Consequently, anonymous mode trades repeat-vote
  resistance (a voter who sheds their cookie can obtain a fresh token) for
  unattributability — strict one-vote-per-person requires the authenticated
  mode (see the signed-token bullet above).
- **What is collected on anonymous polls, and who can see it.** Only two
  auxiliary fields are stored alongside an anonymous ballot: the signed voter
  id (random hex, no personal data) and `client_ip_hash` — a digest of the
  client address resolved by `polls.throttling.client_ip()`, collected solely
  for the per-IP abuse cap above. Staff can see the digest in the Django
  admin's Ballot page, but it neither identifies a voter nor can it be turned
  back into an address; it is never displayed on the public site.
  Authenticated polls record no IP data at all. If you operate this app under
  a data-protection regime, state this collection in your own privacy notice
  before accepting anonymous votes.
- **IP retention policy for anonymous ballots.** **Raw-address retention is
  zero, at every point in a ballot's life.** The address exists only
  transiently in request memory while a vote is processed; the database
  receives only a 128-bit truncated HMAC-SHA256 of it (`client_ip_hash`),
  whose subkey is derived from `SECRET_KEY` and rotated every 24h — the
  cap's rolling window (see `polls.throttling.anonymized_ip`). The digest is
  non-reversible without the secret key (a leaked database dump alone yields
  nothing — an unkeyed hash of an IPv4 address would be worthless, since the
  whole address space fits in a lookup table) and short-lived by
  construction: it can only match cap lookups during the 24h window it was
  minted in, so it expires functionally rather than on a schedule, and no
  retention period or purge job is needed — there is nothing reversible or
  identifying in storage to expire. Within a single window the same address
  yields the same digest on every poll (that is what lets the cap count per
  address), so ballots from one address are correlatable across polls inside
  that window — never across windows, and never back to an address. After
  its window a digest is inert: the cap never consults one older than its
  window, it remains on the ballot row purely as an irreversible artifact,
  and it disappears when the ballot itself is deleted (an admin action,
  which also recounts the poll). Operators whose own data-protection rules
  require even the inert digests to be dropped on a schedule can null the
  column on ballots older than one window from a scheduled task — safe at
  any time, since no enforcement path ever reads a digest outside its
  window. Migration `0006_anonymize_ballot_client_ip` converted every raw
  address recorded by earlier versions to the digest of its own window and
  dropped the raw column, so rows predating this policy hold nothing
  reversible either.
- **Counter integrity.** `Ballot.user` is `SET_NULL`, so deleting a user never
  cascades their ballots (or the counters that count them) away. The admin
  makes the denormalised counters read-only, locks `poll_type` and choice
  edits once a poll has ballots, recounts counters after ballot/vote row
  deletions, and refuses hand-made Ballot/Vote rows entirely (their add
  forms were empty and their submit crashed with a raw 500 — the vote path
  is the only writer); `python manage.py recount_poll` repairs any residual
  drift from the `Vote` rows.
- **Output escaping.** All user content is rendered through Django's
  auto-escaping template engine; no user-supplied HTML is trusted.

---

## Key concepts & distinctions

**Anonymous vs. authenticated voting.** Anonymous polls accept a signed token
in a per-poll cookie; no account is needed. Authenticated polls require
sign-in and enforce uniqueness per user. The mode is chosen per poll at
creation.

**One vote per token vs. one vote per human.** Anonymous voting enforces one
vote per *valid voter token / browser identity*, **not** one vote per human.
A determined user can clear cookies (or wait for the token to expire, after
which a fresh token is minted) and vote again. The token prevents casual
double-voting and forgery, not determined multi-voting. Use authenticated
polls if one-vote-per-identity must be tied to an account.

**Hiding results vs. closing voting.** `results_frozen` hides the live result
counts from non-owners (voters see the form, owners/superusers see the
results) but does **not** stop voting. `expires_at` closes voting: after the
expiry, `cast_vote()` raises `PollClosed` and no ballot is accepted. The two
are independent — a poll can be frozen-while-open, or closed-while-unfrozen.

**SQLite testing vs. PostgreSQL concurrency testing.** The default test
database is SQLite, which serialises writers via a database-level lock and
raises `SQLITE_LOCKED` on concurrent table writes. This is fine for unit
testing the logic, but it does **not** exercise PostgreSQL's row-level
`select_for_update()` locks. The threaded concurrency test is therefore gated
on PostgreSQL. See [Testing → PostgreSQL](#postgresql).

**Local development vs. production configuration.** Local dev uses SQLite, the
same compiled Tailwind stylesheet as production, `DJANGO_DEBUG=True`, a console
email backend, and a per-process locmem cache. Production uses PostgreSQL, a shared cache (Redis/memcached), an
SMTP email backend, `DEBUG=False` (the fail-safe default, with HSTS / Secure
cookies / HTTPS redirect, and a required secret key), and a locally built
Tailwind stylesheet. All of this is selected by environment variables — the
same code runs in both.

---

## URL routes

| URL | View | Notes |
| --- | --- | --- |
| `/` | `HomeView` | Paginated list of polls (annotated counts, no N+1) |
| `/create/` | `PollCreateView` | Login required |
| `/<slug>/` | `PollDetailView` | Vote form OR live results |
| `/<slug>/vote/` | `VoteView` | POST; returns results partial (HTMX); throttled |
| `/<slug>/results/` | `ResultsPartialView` | Polled every 3s by HTMX |
| `/<slug>/results-page/` | `PollResultsView` | Full-page results |
| `/<slug>/widget/` | `WidgetView` | iframe-embeddable; `frame-ancestors *` |
| `/<slug>/share/` | `ShareView` | Share URL + QR + embed snippet |
| `/<slug>/qr.png` | `QRCodeView` | QR code PNG of the share URL |
| `/<slug>/freeze/` | `FreezeToggleView` | Owner/superuser toggles result freeze |
| `/accounts/signup/` | `SignUpView` | Registration; signs the new account in automatically |
| `/accounts/login/`, `/accounts/logout/`, `/accounts/password*` | Django built-in auth | Templates provided for every auth view |
| `/admin/` | Django admin | Poll, Choice (inline), Ballot, Vote registered |

---

## Known limitations

- **Anonymous voting is one-per-token-browser, not one-per-human.** A user who
  clears cookies or waits for token expiry (7 days) can obtain a fresh token
  and vote again; the per-IP ballot cap (3 per rolling 24h per poll) slows
  scripted repetition of exactly that. Tie voting to accounts for
  one-vote-per-identity.
- **Cross-origin embedded anonymous voting is limited by third-party cookie
  restrictions.** The widget sets a SameSite=Lax voter cookie, which works for
  same-origin embedding (the share-page preview). Cross-origin iframes cannot
  rely on third-party cookies (blocked by modern browsers), so anonymous voting
  inside a cross-origin widget is not guaranteed to work; the widget still
  renders and votes work for authenticated users via their session. For
  cross-origin anonymous embedding, host the widget on the same origin or have
  the embedder proxy the vote.
- **MySQL is not a verified production backend.** Migrations, partial unique
  constraints, and `select_for_update()` behaviour have been designed for
  PostgreSQL; MySQL has not been tested.
- **Dev throttle is per-process.** With the default `LocMemCache` the
  vote-attempt throttle is per worker process. Production must configure a
  shared cache backend for a consistent counter.
- **The compiled Tailwind stylesheet is committed.** `static/css/tailwind.min.css`
  is built from `static/css/tailwind.src.css` + `tailwind.config.js` and
  checked in, so deploys need no Node toolchain; rebuild and commit it after
  changing Tailwind classes (`npm install && npm run build:css`). A stale
  stylesheet only means new/renamed classes render unstyled — the test suite
  pins the pages' asset URLs so a forgotten build is easy to spot.

---

## Seeded demo polls

`python manage.py seed_polls` creates (idempotently — re-running skips polls
that already exist by title):

1. **Which feature should we build next?** — anonymous, single, expires in 7 days.
2. **Rank our next team social event** — anonymous, ranked, never expires.
3. **Best code editor for the team?** — authenticated, single.
4. **Lunch pick for Friday (closed example)** — anonymous, single, already expired.
5. **Conference talk topics — results hidden** — anonymous, single, owner-frozen.

Each poll comes with pre-cast votes so the result bars aren't empty on first
load.

---

## Project layout

```
Community-Voting-Polling-App/
├── manage.py
├── requirements.txt          # 4 pinned packages
├── README.md
├── db.sqlite3                # created by migrate
├── package.json + tailwind.config.js   # Tailwind build (npm run build:css)
├── static/                   # compiled tailwind.min.css + src, premium3d.css,
│                             # js, vendored htmx.min.js + three.min.js, favicon.ico
├── config/                   # Django project package
│   ├── settings.py           # CSP_* + POLL_SETTINGS + env-driven DB/email/cache
│   ├── urls.py               # incl. /favicon.ico redirect
│   └── ...
├── polls/                    # the app
│   ├── models.py             # Poll, Choice, Ballot, Vote + cast_vote() + recount()
│   ├── views.py              # all class-based views
│   ├── forms.py              # PollCreateForm, ChoiceFormSet, vote forms, SignUpForm
│   ├── signing.py            # anonymous token mint/verify
│   ├── middleware.py         # CSP middleware (nonce + headers)
│   ├── throttling.py         # vote-attempt rate limiter
│   ├── exceptions.py         # PollClosed / AlreadyVoted / InvalidVote / RateLimited
│   ├── context_processors.py # poll_settings + csp_nonce
│   ├── templatetags/poll_extras.py   # {% percentage_bar %}, {% pct %}, {% has_voted %}
│   ├── management/commands/seed_polls.py    # demo data (DEBUG-only)
│   ├── management/commands/recount_poll.py  # rebuild counters from Vote rows
│   ├── migrations/           # 0001 initial, 0002 index, 0003 rank CheckConstraint,
│   │                         # 0004 integrity_guards (SET_NULL, client_ip, CI uniqueness),
│   │                         # 0005 anonymous_ballot_privacy (scrubs account links),
│   │                         # 0006 anonymize_ballot_client_ip (raw IP → rotated digest)
│   └── templates/polls/      # base, home, detail, create, share, widget, partials/
└── templates/registration/   # signup, login, logged_out, password change + reset
```
