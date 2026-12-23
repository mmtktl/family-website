# Our family

Private Flask website for **mmtktl** and **selisko**, deployed on OpenShift through
AAP 2.6. Password hashes and database credentials come from HashiCorp Vault via
Vault Secrets Operator. PostgreSQL stores task history, trades, cached prices and
the shared shopping list.

- **Home:** the landing page, followed by Savings in navigation. The Daily tasks page has been retired; historical task records remain stored.
- **Shopping list:** paste Markdown category headings and checkboxes, append more
  items, check purchases off, and clear the whole list with one button. Both users
  share the same saved list; check-offs survive reloads and restarts.
- **Football:** Today, Games and Table pages for the Turkish Süper Lig, Premier
  League, La Liga, Bundesliga, UEFA Champions League and UEFA Europa League.
  Games defaults to Beşiktaş, with a team selector, next three fixtures, last match
  and five-result W/D/L form. Quick league filters show fixtures for the selected
  day; Table shows ESPN's current standings, including UEFA league phases/groups.
  Team views cover only these six competitions, so domestic cups and friendlies
  are excluded. Match times and Today grouping automatically follow your device's
  timezone, including daylight-saving changes. JavaScript detects the IANA zone;
  the configured family timezone is the labelled fallback without JavaScript.
- **Savings:** buy/sell trades, fractional shares, corrections and deletion of
  mistaken entries; remaining shares, average cost, realized and unrealized gains.
- **Individual or combined view:** both users can view both portfolios; each can
  modify only their own trades. Totals remain separate for each currency.
- **Prices:** an OpenShift CronJob fetches Yahoo quotes every 15 minutes. Missing,
  mismatched and stale quotes are visible. A failed refresh keeps the last price.
- **Display:** monetary amounts use currency symbols/codes and thousands separators.
  Holdings show cached stock names beneath tickers; long names have an ellipsis,
  a full-name hover tooltip, and expand on keyboard focus. Names populate on the
  next successful price refresh. Deployment's `init-db` creates the additive
  `instrument` table without altering existing trades or quotes.
- **Authentication:** exactly two named accounts, scrypt hashes, HTTPS cookies,
  CSRF checks and an eight-hour session. No default passwords or public sign-up.

## Deploy / migrate

Start with [the platform setup guide](docs/platform-setup.md). It contains ordered
instructions and example resources for your **other infrastructure repository**:
Vault policy/auth/sync, PostgreSQL, backups, AAP RBAC/credentials/EE, and migration
from the existing SQLite deployment. No live infrastructure has been changed by
these files. Operator installation and cluster-specific settings remain prerequisites.

The [AAP-compatible playbook](deploy.yml) expects a prepared namespace, synchronized
Secrets, healthy PostgreSQL, an enabled OpenShift registry, and an injected
kubeconfig. It builds the image in OpenShift, initializes the schema, deploys the
web app and scheduled worker, and checks HTTPS. It does not prompt for passwords,
create credentials, or mutate shared Vault/AAP/database storage resources.

Local invocation with the same prerequisites:

```shell
source /Users/mkutlu/git-repos/.venv3.11/bin/activate
export KUBECONFIG=/absolute/path/to/scoped-kubeconfig
export FAMILY_CLUSTER_CA=/absolute/path/to/combined-ca.pem
make deploy
```

Set nonsecret environment-specific values in [config.yml](config.yml).
The website remains at `https://family.apps.ocp4.thekutlu.de` by default.
Do not remove the old `family-data` PVC: see the guide's consistent backup and
`import-tasks` procedure. Existing shared-account credentials are intentionally
replaced, so schedule a short maintenance window for the first cutover.

## Development and validation

```shell
source /Users/mkutlu/git-repos/.venv3.11/bin/activate
make install
make test
make syntax-check
```

Tests use disposable SQLite databases and mocked Yahoo responses; they cover
login, CSRF, ownership, overselling, corrections, decimals, missing/stale prices,
manifest constraints and the allowlisted build context. PostgreSQL/OpenShift/Vault
integration still needs the acceptance checks in the platform guide.

For manual development, provide `FAMILY_USERS_JSON`, `FAMILY_SESSION_KEY`, and
`FAMILY_DATABASE_URL` through your local secret workflow, then run:

```shell
python -m flask --app app init-db
python -m flask --app app refresh-prices
```

Use a PostgreSQL URL (`postgresql+psycopg://…`) for production. Local tests can use
`sqlite:////absolute/path/family.sqlite`. Cookies require HTTPS; a local development
server needs HTTPS and `FAMILY_HOSTNAME=localhost`. Do not disable production cookie
security. The current schema initializer creates missing tables; future column
changes need explicit migrations.

If the macOS Python installation lacks a default CA bundle, set
`SSL_CERT_FILE="$(python -m certifi)"` in the activated environment before a local
quote refresh. Keep TLS verification enabled. The UBI container uses its system
CA trust; any cluster HTTPS interception CA must be installed through your normal
image/cluster trust configuration.

Keep one web replica and one Gunicorn worker: the five-attempts/minute login
limiter is process-local. Configure an ingress-level limiter before scaling.
Trades use database transactions and per-owner row locks to prevent concurrent
overselling. Edit forms also reject stale revisions.

## Shopping list

Open **Shopping list** in the navigation (`/shopping`). Paste a list such as:

```markdown
## Fruit & vegetables
- [ ] Tomatoes
- [ ] Apples

## Dairy
- [x] Milk
```

Click **Add to list** to start, or **Append to list** to keep existing items and
add more. Repeated category headings appear together. Plain bullets, numbered
lists, one item per line and Markdown code fences around a pasted list are also
accepted. Bare appended items go into **Other items**. Unicode text is preserved;
unsupported inline Markdown, links and HTML remain escaped, literal text.

Tap an item to mark it bought or still needed. With JavaScript, the checkbox and
counts update without reloading; ordinary form submission works without it.
**Clear list** empties the shared list in one click, without a confirmation step.
Login and CSRF protection apply to every change. An older tab cannot clear or
overwrite newer changes; a conflict shows the latest list and keeps pasted text
so it can be submitted again.

Lists are limited to 500 items and 20,000 characters, saved in the additive
`shopping_list` table alongside a revision number. Include it in normal PostgreSQL
backups. Deploy through the existing AAP job so `init-db` creates and initializes
the table before rollout. No additional Vault secrets, dependencies, background
jobs or external data collection are needed. The list starts empty; reference
shopping data is not seeded into the application.

## Limits

Yahoo access is unofficial and best-effort, with no paid API or uptime guarantee.
The page displays quote timestamps and never treats a missing quote as a zero
price. Average-cost calculations exclude dividends, fees, taxes and automatic
stock splits; currencies are not converted or summed together. Back up PostgreSQL
off-cluster and test restoration before relying on the data. A single database
instance on SNO is not highly available.

## Football data and deployment

Football uses ESPN's public, undocumented JSON feeds without an API key. These
feeds can change or become unavailable. Fixtures, teams and standings are stored
in the additive `football_cache` table. `CronJob/family-football` wakes every
five minutes (`family_football_schedule` in [config.yml](config.yml)) and reads
persisted due times before making any HTTP requests:

| Data | Polling policy |
| --- | --- |
| Fixtures / corrections | Daily at 06:00 Europe/Berlin; next tick catches missed runs |
| Team names / badge metadata | Every seven days |
| Final results | First check 2½ hours after kickoff, rounded up to the next tick; at most four checks, at least 30 minutes apart |
| Standings | After newly collected final results, plus the daily refresh |

Finished, postponed, cancelled and abandoned matches receive no result checks.
Unconfirmed kickoff times are handled by daily refreshes. Result checks are
limited to the first eight hours after kickoff; unresolved results are left to
the daily refresh. Matches in the same competition/date share a scoreboard
request. Once ESPN reports a final result, result polling stops for that match.
Failed daily/weekly component requests retry at most three times per Berlin day,
at least an hour apart. Cached data is preserved independently per component.
Idle scheduler ticks make **zero** ESPN requests. The price schedule is unchanged.

Each Football page has a **Refresh football data** button. It writes one shared
request to the additive `football_refresh` table; the next worker check (normally
within five minutes) refreshes fixtures and standings for all six competitions,
even when the daily refresh is not due. Team metadata keeps its weekly policy.
Only one request can be queued/running at a time, and both users share a five-minute
cooldown. The page shows queued/running/completed/failed status; reload to see
progress and refreshed data. Login and CSRF protection apply. The web pod still
makes no ESPN requests and needs no Kubernetes API credentials.

The normal AAP deployment initializes the table and applies the CronJob.
No additional Vault secrets, Python packages or app-pod internet access are needed.
Price and football jobs have separate worker network policies, each allowing
database/DNS and HTTPS egress. The app also manages `family-football-database`, a
narrow PostgreSQL ingress policy for football pods on TCP 5432, so an existing
infrastructure-owned database policy cannot inadvertently exclude this worker.
Web pods still have only database/DNS egress. Browser badge images are allowed
only from `https://a.espncdn.com` in addition to the existing image sources.

Pages do not contact ESPN directly. Until the first successful scheduled refresh,
they show a waiting message. For immediate initial population after deployment,
a platform operator can run:

```shell
oc -n family create job --from=cronjob/family-football family-football-initial
```

For subsequent manual refreshes choose a new Job name. For local execution with
the app environment configured, run `python -m flask --app app refresh-football`.
Both invocations respect due times and retry limits; they do not force a refresh
of already current data unless a manual request is queued. An empty cache is
initialized immediately on the first run. A worker interrupted during a manual
refresh resumes that request on a subsequent run; its advisory lock prevents
overlapping workers. The usual schema job creates the queue table on redeployment.
The page displays component failure warnings and flags fixture snapshots older
than 26 hours. It shows separate fixture, final-result-check and table timestamps.
Scores are final results, not live updates: reload for the latest saved data.
The initial worker run bootstraps the previous, current and next calendar years;
subsequent daily passes fetch only current/next-year fixtures. Previous-year
history is bootstrapped again when the calendar year changes. ESPN event IDs
deduplicate matches, and valid historical data remains cached.
Only published fixtures appear, so a team may have fewer than three future games.
W/D/L form is newest first, from that team's perspective, with ESPN's winner flags
used for penalty shootouts. Table selection uses ESPN's current season/phase.

Device timezone detection uses `Intl.DateTimeFormat` without geolocation or
third-party scripts. A first visit may reload once to apply the detected zone;
the timezone then travels with football links/forms and a session cookie. It is
rechecked on page load and when the tab becomes visible after travel/OS changes.
Kickoff times, dates, Today grouping and data timestamps all use that zone. The
polling schedule stays in Europe/Berlin regardless of where a user is travelling.
Football pages permit only same-origin scripts; other pages still block scripts.

The temporary reference image is not used by the app and is excluded from its
allowlisted OpenShift build context; it can be removed after development.

[Detailed infrastructure and operations guide](docs/platform-setup.md)
