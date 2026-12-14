# Vault, OpenShift and AAP setup

These are proposed changes for your **other infrastructure repository**. They have
not been applied to the cluster. Adapt operator versions, Vault TLS address, auth
mount, storage class and namespace conventions to that repository before applying.
The app playbook only deploys app resources into an already prepared namespace.

## Ownership and data flow

```mermaid
flowchart LR
  V[Vault KV v2] -->|VSO / Kubernetes auth| S[OpenShift Secrets]
  S --> W[Flask website]
  S --> P[PostgreSQL]
  A[AAP 2.6 job] --> B[OpenShift binary build]
  B --> J[Schema initialization Job]
  J --> P
  B --> W
  B --> C[15-minute CronJob]
  C -->|HTTPS| Y[Yahoo Finance]
  C --> P
  W --> P
```

| Repository | Owns |
| --- | --- |
| Infrastructure repository | Namespace, Vault policy/auth role, VSO installation and resources, PostgreSQL operator/cluster/storage/backups, AAP credential type/job template/RBAC, registry prerequisites |
| This application repository | Flask app, database schema, app service/network policies/Route, image build, schema Job, quote CronJob |
| Vault only | User password hashes, session key, database password and connection URL |

Use a dedicated database, never the AAP or Vault internal databases. The examples
use CloudNativePG (CNPG); if you already manage PostgreSQL with another operator,
reuse that operator and adapt the service/CA names and network-policy labels.

## 1. Prepare namespace and operators

In the infrastructure repo, add reviewed installations of Vault Secrets Operator
(VSO) and CloudNativePG compatible with your OpenShift version. Verify their CRDs
are established before applying the examples. Configure CNPG's OpenShift support
as required by the installed version; do not grant the website privileged/anyuid SCC.
Keep the existing internal OpenShift registry enabled and persistent. The optional
[registry playbook](../registry.yml) remains a separate cluster-admin operation.

Use the Namespace and ServiceAccount in [vault-sync.yml](platform/vault-sync.yml).
If `family` already exists, preserve its resources and `family-data` PVC. The
namespace must have `app.kubernetes.io/part-of: family-demo` for the deployment guard.
Create `Secret/vault-ca` in `family` with **only** the public CA certificate under
`ca.crt`. Set the VaultConnection address to a TLS hostname covered by its server
certificate. Do not copy Vault unseal keys or a root token into this namespace.

## 2. Configure narrowly scoped Vault Kubernetes authentication

Reuse your existing Kubernetes auth mount; do not overwrite its shared config.
Verify its API endpoint/CA and TokenReview configuration for this OpenShift cluster.
Vault's reviewer identity needs TokenReview permissions. VSO needs its normal
operator permissions to request a token for `family/family-vault`.

Manage this policy and role declaratively through your existing Vault automation:

```shell
vault policy write family-read docs/platform/vault-policy.hcl
vault write auth/kubernetes/role/family \
  bound_service_account_names=family-vault \
  bound_service_account_namespaces=family \
  audience=vault policies=family-read ttl=1h
```

The [policy](platform/vault-policy.hcl) reads only `secret/data/family/auth` and
`secret/data/family/database`. Adjust `secret` consistently if your KV v2 mount has
another name. Do not give the app pod a Vault token or allow access to other apps.
See [Vault Kubernetes authentication](https://developer.hashicorp.com/vault/docs/auth/kubernetes).

## 3. Seed secrets securely (not in Git or AAP extra variables)

Vault KV v2 at `secret/family/auth` must contain:

- `FAMILY_USERS_JSON`: a JSON **string** mapping exactly `mmtktl` and `selisko` to
  Werkzeug scrypt password hashes.
- `FAMILY_SESSION_KEY`: a random secret of at least 32 characters.

Use an authenticated Vault CLI session with write access, on your trusted workstation:

```shell
set -o pipefail
/Users/mkutlu/git-repos/.venv3.11/bin/python scripts/vault_auth_payload.py |
  vault kv put -mount=secret family/auth -
```

The helper prompts privately for both passwords (16–128 characters), hashes them,
and pipes the JSON directly to Vault. It also creates a new session key. Do not run
it through AAP job logging, redirect its output to Git, or paste its output in chat.
Re-running deliberately resets both passwords and invalidates existing sessions.
For changing just one password, preserve the other user's hash and rotate the
session key in the same Vault update.

At `secret/family/database`, securely supply these three fields through your
existing secrets provisioning workflow:

| Key | Value |
| --- | --- |
| `username` | `family` |
| `password` | A new randomly generated database password |
| `FAMILY_DATABASE_URL` | `postgresql+psycopg://family:<URL-encoded-password>@family-postgres-rw.family.svc:5432/family?sslmode=verify-full&sslrootcert=/etc/postgresql-ca/ca.crt&connect_timeout=10` |

Percent-encode the password's URL component; the decoded password must match the
`password` field. Do not put an actual password in a shell argument. The app mounts
only CNPG's public `ca.crt`, not the CA private key. Keep this URL and the role
password consistent when rotating them.

Apply the [VSO resources](platform/vault-sync.yml) from the infrastructure repo.
They create three Secrets: `family-auth`, `family-database`, and
`family-postgres-login`. VSO polls every minute; app Secret changes restart the web
Deployment. CronJobs read current Secrets each time a new Job starts. The example
intentionally sets `overwrite: true` for the old `family-auth` Secret.

**Migration timing:** synchronizing the new auth Secret restarts the old website,
whose old code expects different keys. Plan a short maintenance window: back up
first, prepare PostgreSQL, then synchronize auth and immediately deploy this app.
You can apply the two database VaultStaticSecrets first and the auth one at cutover.

Verify sync without exposing values:

```shell
oc -n family get vaultauth,vaultstaticsecret
oc -n family get secret family-auth family-database family-postgres-login
```

Troubleshoot VSO conditions/events, Vault policy path, role binding and TLS trust.
Do not print Secret YAML into job logs. VSO's synchronization and rollout behavior
are described in its [secret-source guide](https://developer.hashicorp.com/vault/docs/deploy/kubernetes/vso/sources/vault)
and [API reference](https://developer.hashicorp.com/vault/docs/deploy/kubernetes/vso/api-reference).

## 4. Provision PostgreSQL and backups

After `family-postgres-login` exists, apply [postgres.yml](platform/postgres.yml).
It creates database `family` owned by role `family`, using a persistent 5Gi volume.
Select and pin an approved PostgreSQL image/version in your infrastructure repo;
the example otherwise uses the installed operator's default. Wait for readiness:

```shell
oc -n family wait cluster/family-postgres --for=condition=Ready --timeout=300s
oc -n family get svc family-postgres-rw
```

Confirm CNPG created `family-postgres-ca` and that the server certificate covers
`family-postgres-rw.family.svc`. The application uses verified TLS to PostgreSQL.
Only the quote worker has general TCP 443 egress; the web and schema pods can reach
DNS and CNPG pods on TCP 5432. If the namespace has additional default-deny policies,
allow app/price pods to reach PostgreSQL and retain CNPG operator, replication,
monitoring and backup traffic according to your installed operator's guidance.
Standard NetworkPolicy does not filter Yahoo by hostname. Use your cluster's
egress firewall/proxy if you require destination restrictions.

One instance on SNO is not HA. Before storing real records, configure an off-cluster
encrypted CNPG backup/WAL archive with an appropriate retention policy, and test a
restore into a separate database. A PVC or Retain policy is not a backup. Keep
storage and its lifecycle in infrastructure code; app deployments must not delete it.

**Database password rotation:** the supplied `bootstrap.initdb.secret` initializes
an empty database; do not assume changing that Secret changes an existing role.
Use your operator's supported password reconciliation for the database owner, or
an approved `ALTER ROLE` workflow, then update the Vault connection URL to match
and verify a fresh connection. Plan for a short mismatch window. Do not blindly
reset a PVC or recreate a cluster to rotate passwords. See CNPG
[bootstrap](https://cloudnative-pg.io/docs/current/bootstrap/) and
[role management](https://cloudnative-pg.io/docs/current/declarative_role_management/).

## 5. Configure AAP 2.6

1. Apply/adapt [aap-rbac.yml](platform/aap-rbac.yml). It creates a namespace-scoped
   deployer plus read access to this namespace's metadata. It grants no storage,
   Vault, or cluster-admin mutation permission. Deployment creation inherently
   permits running code with this namespace's secrets; keep this identity trusted.
   Confirm the cluster's builder service account can push to its internal registry.
2. Build an execution environment using [execution-environment.yml](../execution-environment.yml).
   This is a starting definition: add your approved `oc` binary (matching the
   cluster) to the EE at `/usr/local/bin/oc`, make it executable, and validate
   `oc version --client`, `python -m certifi`, and the `kubernetes.core` collection.
   Use the licensed AAP 2.6 EE base available to your organization and pin its digest.
   The EE needs deployment dependencies, not Flask or PostgreSQL libraries: those
   are built into the application image by OpenShift. Push the EE to your registry
   and register it in AAP. See Red Hat's
   [execution environment guidance](https://docs.redhat.com/en/documentation/red_hat_ansible_automation_platform/2.6/get_started-con_gs_execution_env).
3. Create an SCM Project pointing to **this application repository** and select a
   reviewed branch/tag. Give AAP its SCM credential only if the repo is private.
4. Create the custom credential type from
   [aap-credential-type.yml](platform/aap-credential-type.yml). Its injectors create
   ephemeral kubeconfig/CA files and set `KUBECONFIG`, `K8S_AUTH_KUBECONFIG`, and
   `FAMILY_CLUSTER_CA`. Supply the `family-deployer` kubeconfig with a current token
   and a CA bundle trusting both the cluster API and website Route. Use your
   existing AAP external credential/Vault integration to source that credential if
   available. Rotate/renew tokens before expiry; do not commit kubeconfigs or use
   `kubeadmin`. The plain OpenShift bearer-token credential alone is insufficient
   for this playbook, because both Ansible and `oc` use one explicit kubeconfig.
5. Create a localhost inventory and Job Template: playbook `deploy.yml`, the new
   EE, the custom credential, job type **Run**, verbosity 0. Disable simultaneous
   jobs, diff mode, and secret-bearing surveys. Override only nonsecret config
   values through controlled extra vars if necessary.
6. Launch. The playbook waits for VSO Secrets, builds an allowlisted context,
   resolves the image digest, runs `init-db` in a bounded Job, then deploys the
   website and `*/15 * * * *` quote CronJob. It verifies rollout and HTTPS login.

The initial schema is additive and idempotent. Future changes to existing table
columns require explicit versioned migrations before deployment; `create_all`
is not a general schema upgrade engine. Serialize deployments of this project.

## 6. Preserve the old SQLite task history

Savings data starts empty. Existing daily tasks can be imported, but **do not
copy a live WAL database file** as a backup. Use SQLite's backup API in the old pod
or take a consistent offline snapshot while the old app is stopped. Store the
backup encrypted, outside the cluster, before changing authentication.

For the cutover, run the new image's `python -m flask --app app init-db` first
(the deploy playbook does this). Temporarily mount a consistent SQLite backup
read-only in a dedicated Job with the same secrets, CA and database network
access as the schema Job, then run:

```shell
python -m flask --app app import-tasks /migration/family.sqlite
```

Import is idempotent and preserves the shared daily checkmarks. It does not import
the old shared login. Keep `family-data` and the backup until you have verified
historical row counts and a restore. The new playbook never deletes the old PVC.

For rollback, suspend `family-prices`, preserve a PostgreSQL backup, and redeploy
this version's last working digest. Rolling back all the way to the old SQLite
app also requires restoring its old auth Secret keys and stopping VSO's ownership
of that Secret; it cannot display new savings records. Plan that separately.

## 7. Acceptance checks

The Football feature adds no secret requirements. Redeploy normally so `init-db`
creates `football_cache` and the playbook creates `CronJob/family-football`.
The football worker has its own `family-football` HTTPS/database/DNS egress policy.
The app also applies `family-football-database`, which permits ingress to
`cnpg.io/cluster: family-postgres` pods only from same-namespace football pods on
TCP 5432. NetworkPolicy requires both the client's egress and server's ingress
to allow the connection. In the infrastructure repository, include `football`
in any explicit database client allowlist alongside `web` and `prices`.
The companion app policy makes this connection work even with an older database
allowlist; it does not change operator or replication access.

If migrating from the former shared worker policy, an existing `matchLabels`
selector can survive Ansible's merge patch alongside a new `matchExpressions`
selector. Both apply together. Separate policy names/selectors avoid that
upgrade ambiguity; the older price policy remains restricted to price pods.
If you have an additional cluster egress firewall/proxy, allow verified
HTTPS to `site.api.espn.com` for the football worker. Browsers load team badges
from `a.espncdn.com`; server-side image proxying is not required.
Wait for the first scheduled refresh or launch a one-off Job:

```shell
oc -n family create job --from=cronjob/family-football family-football-initial
oc -n family logs -f job/family-football-initial
```

Then verify Football → Today, Beşiktaş's default Games view, a different team's
W/D/L results, league/date filters and domestic/UEFA tables. No data should be
invented when ESPN returns no fixtures; failed refreshes preserve the last cache.
The worker CronJobs have independent concurrency locks and deadlines. Include
the football cache in normal PostgreSQL backups; it can also be rebuilt from ESPN.

The football CronJob now ticks every five minutes in `Europe/Berlin`. Each tick
checks persisted due times: fixtures/tables daily at 06:00 Berlin time, team
metadata weekly, and grouped final-score checks from 2½ hours after kickoff
(four attempts maximum, 30 minutes apart). No due work means no ESPN calls.
Failures retain cached data, with bounded retries; daily corrections catch
unresolved results. A manually created Job also respects this policy. Price
polling remains every 15 minutes. Redeploy to apply the revised football schedule;
no database column migration or new secrets are needed. The additive
`football_refresh` table is created by the existing schema job. The Football UI's
manual refresh button queues one shared request for the next worker check,
normally within five minutes. It refreshes fixtures/tables on demand with a
five-minute shared cooldown. Status is visible after reloading the page. A queued
manual request bypasses fixture/table due times and their backoff; team metadata
remains weekly. No web-pod egress or Kubernetes API RBAC changes are required.

Football kickoff times and Today grouping follow the browser/device IANA
timezone. JavaScript performs on-device detection and same-origin navigation;
no geolocation permission is used. Without JavaScript, the family timezone is
shown explicitly as the fallback. Check a midnight-crossing fixture in browser
contexts set to Europe/Berlin and America/New_York, including DST dates.

- Sign in as each user with their distinct password; verify the old `family`
  login fails. Check HTTPS, CSRF, logout and forbidden edits to the other user.
- Enter a sample buy of 10 shares at 100 and sell 5 at 120 in a test portfolio:
  remaining cost is 500, realized gain 100; at a quote of 130, unrealized gain 150.
- Compare individual filters with combined currency totals. Ensure missing quotes
  show incomplete totals rather than zeros interpreted as losses.
- Inspect `oc -n family get cronjob,jobs` and price-job status. For an immediate
  refresh, a platform operator can run
  `oc -n family create job --from=cronjob/family-prices family-prices-check-001`.
- Confirm Yahoo access from the worker and DNS/database TLS from all app jobs.
  Provider errors must retain the previous price and show a failure/overdue state.
- Re-run the AAP deployment and confirm trades survive. Test an off-cluster
  database restoration before relying on the portfolio.

## Library deployment

Deploy the shared Library through
the existing AAP application job: the existing schema Job adds `library_state`,
`library_shelf`, `library_book`, `library_bookcase`, `library_shelf_placement` and
`library_book_metadata`
before the web/worker rollout. The tables store
book order, notes, reading state, cached metadata and binary cover images. Include
them in the existing PostgreSQL backups; restoring only the external metadata
would lose the family's arrangement and notes. The additive bookcase upgrade
places existing shelves into the initial bookcase and preserves their book order.
Include both bookcase and placement tables in backups. Bookcase width is only
a browser preference; the shared case order and shelf placement live in PostgreSQL.
`library_book_metadata` stores per-field provider attribution and manual-description
protection; it is added without altering existing book rows. Include it in backups.

The `family-library` CronJob runs `flask --app app refresh-library` every five
minutes. It consumes only explicitly queued additions/refreshes, at most five
books per run. Ready and failed books cause no automatic requests; browsing has
no internet dependency. A PostgreSQL advisory lock prevents overlapping workers;
an interrupted request is recovered by the next run. Failed lookups preserve
saved fields and need a manual refresh. Partial lookups show a warning if a
description, rating or cover is unavailable. A manual refresh can replace the
title/author with source details; reading notes and protected descriptions remain
unchanged. Missing provider values never clear cached descriptions, ratings or
covers. Google Books is tried first and Open Library fills missing fields. Source
labels remain attached to retained values, including legacy Open Library ratings.

App-managed policies allow `family.thekutlu.de/component: library` to use DNS,
HTTPS and PostgreSQL. `family-library-database` permits only that same-namespace
component into the family CNPG pods on TCP 5432. If the infrastructure repository
maintains its own explicit database allowlist, include `library` alongside
`web`, `prices` and `football`. Do not grant the web pod external egress.
If cluster-level egress rules restrict external domains, permit HTTPS to
`www.googleapis.com`, `books.google.com`, `books.googleusercontent.com`,
`openlibrary.org`, `covers.openlibrary.org`, `archive.org` and its cover storage
subdomains. The downloader validates redirect destinations and image formats;
the browser loads saved covers only from the authenticated application.

Goodreads is an outbound ISBN search link. Google Books/Open Library ratings are
labelled separately. The worker
spaces outbound requests at least 1.05 seconds apart; unknown ISBNs remain
editable and show a useful failure state. Books are not periodically refreshed.

### Google Books key in the infrastructure repository

1. Enable the **Books API** in a Google Cloud project and create an API key,
   restricted to that API. See [Google's key setup](https://developers.google.com/books/docs/v1/using#APIKey).
   If restricting by source IP, use the cluster worker's stable public egress IP.
2. Store the key securely at Vault KV v2 `secret/family/book-metadata`, field
   `FAMILY_GOOGLE_BOOKS_API_KEY`, using your existing provisioning workflow.
   Do not put its value in Git, AAP variables, browser configuration or CLI arguments.
3. Add a read capability for `secret/data/family/book-metadata` to the existing
   `family-read` Vault policy, and manage the optional
   [book metadata VaultStaticSecret](platform/book-metadata-vault-sync.yml) in the
   infrastructure repository. It creates `family/family-book-metadata` containing
   that field. Use the same `family` VaultAuth as the other app Secrets.
4. Deploy this application revision through AAP, including the additive schema
   Job. Only `family-library` has an optional `secretKeyRef` to this new Secret;
   web, football and price pods do not receive the API key. New Jobs read the
   current value, so rotation needs no web-pod restart.
5. On an existing book choose **Refresh book information**, wait for the worker,
   and reload. Existing books are deliberately not bulk-refreshed on deployment.

Google documents an API key or OAuth token for identifying public API requests.
The worker can attempt an unkeyed lookup, but access/quota errors trigger the Open
Library fallback with a visible warning. Supplying the key gives Google requests
the project's configured quota; provider availability and coverage are not
guaranteed. The key is sent only in the `X-Goog-Api-Key` header to the Books API,
and removed on cross-host redirects. It is not stored with book metadata.

After deploying, create a shelf and add an ISBN, then wait for the next worker
tick and reload. To process the pending queue immediately:

```shell
oc -n family create job --from=cronjob/family-library family-library-check-001
oc -n family logs -f job/family-library-check-001
```

Use a unique Job name for each check. This consumes existing requests and does
not refresh an already completed book unless the user queues it. Verify mouse
and touch ordering after reload, and confirm the second user sees the same
collection.

## Quote and accounting limits

Yahoo's chart endpoint is free to call without an API key but is unofficial,
can return 429/block requests, and has no availability guarantee. The
[yfinance project](https://github.com/ranaroussi/yfinance) documents Yahoo's
personal-use context. This app calls the chart endpoint directly with a timeout
and bounded response size; it does not retry aggressively. Confirm the use fits
Yahoo's terms. A successful fetch does not imply a live exchange price; the page
shows the provider's market timestamp and the last successful fetch separately.

The ledger uses weighted average cost, ordered by trade date and entry time for
same-day trades. Record same-day buys/sells in their actual sequence. It excludes
fees, taxes, dividends and automatic split adjustments; correct split-affected
history deliberately before interpreting returns. Currency totals are separate;
GBp/GBX quotes are converted to GBP. No FX-based grand total is fabricated.
This is portfolio tracking, not a tax-reporting or brokerage reconciliation system.
