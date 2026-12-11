# Our family

Private Flask website for **mmtktl** and **selisko**, deployed on OpenShift through
AAP 2.6. Password hashes and database credentials come from HashiCorp Vault via
Vault Secrets Operator. PostgreSQL stores task history, trades and cached prices.

- **Home:** the landing page, followed by Savings in navigation. The Daily tasks page has been retired; historical task records remain stored.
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

## Limits

Yahoo access is unofficial and best-effort, with no paid API or uptime guarantee.
The page displays quote timestamps and never treats a missing quote as a zero
price. Average-cost calculations exclude dividends, fees, taxes and automatic
stock splits; currencies are not converted or summed together. Back up PostgreSQL
off-cluster and test restoration before relying on the data. A single database
instance on SNO is not highly available.

[Detailed infrastructure and operations guide](docs/platform-setup.md)
