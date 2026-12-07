# Our family — portable OpenShift demo

A small private family website at **https://family.apps.ocp4.thekutlu.de**:

- **Home:** Hello, world and today's progress.
- **Daily tasks:** Water the plants; Take a family walk. Everyone using the
  shared account sees the same checkmarks. Progress is saved on a persistent
  volume; each new calendar day starts unchecked (Europe/Berlin by default).
- **Login:** one shared family account, no registration, no default password.
  Passwords are scrypt-hashed. Forms have CSRF checks; session cookies are
  HTTPS-only, HttpOnly, SameSite=Lax and expire after eight hours.

This entire directory is standalone. It does **not** import the parent repo's
inventory, roles, Ansible settings, Vault credentials, or AAP database.

## Deploy to the existing SNO cluster

Prerequisites: healthy OpenShift, working `oc`, Python 3.11+ virtualenv, a
working `lvms-vg1` StorageClass, enabled internal image registry and builds,
and the existing trusted wildcard ingress certificate. Deploy with an admin
account: the playbook creates a namespace and changes **only this app's**
backing PV reclaim policy to Retain. It never grants SCC privileges.

1. Activate your environment and enter this directory:

   ```bash
   source /Users/mkutlu/git-repos/.venv3.11/bin/activate
   cd /Users/mkutlu/git-repos/lab/apps/family
   ```

2. Select the **same kubeconfig for oc and Ansible**. Set this to your real
   kubeconfig file, not a Vault initialization JSON:

   ```bash
   export KUBECONFIG="/absolute/path/to/your/kubeconfig"
   export K8S_AUTH_KUBECONFIG="$KUBECONFIG"
   oc whoami
   ```

   If login expired, refresh it with an interactive password prompt:

   ```bash
   oc --kubeconfig "$KUBECONFIG" \
     --certificate-authority "$(python -m certifi)" \
     login https://api.ocp4.thekutlu.de:6443 -u kubeadmin
   ```

3. Install dependencies and run checks:

   ```bash
   make install
   make test
   make syntax-check
   ```

4. **One-time prerequisite on your current SNO:** the read-only inspection on
   2026-12-07 found the internal registry set to `Removed` (disabled), while
   `lvms-vg1` exists. To use the in-cluster build workflow, explicitly enable
   the shared internal registry:

   ```bash
   make registry
   ```

   Read the prompt and type **ENABLE** only if you want this cluster-wide
   change. [registry.yml](registry.yml) creates a separate **10Gi LVM PVC** in
   `openshift-image-registry`, configures one registry replica with Recreate,
   marks its backing PV Retain, and waits for operator readiness. It refuses
   to replace another existing storage configuration. It does not expose a
   new public registry Route or change Vault/AAP. This prerequisite has **not**
   been executed automatically. Keep the registry and its storage even if you
   later remove the website. Ensure the thin pool has sufficient physical
   free space; PVC requests alone do not prove capacity. Registry image layers
   are independent from the family's SQLite volume. Other applications can
   use this same registry later.

   If you do not want a shared internal registry, stop here; use a separately
   reviewed external-registry build/deploy design instead. That alternative
   is not implemented in this demo.

5. Deploy the website:

   ```bash
   make deploy
   ```

   The password prompt is private and asks for confirmation. Choose a unique
   password of **16–128 characters** and save it in your password manager.
   Username defaults to **family**, configurable in [config.yml](config.yml).
   Do not supply passwords as command-line `-e` values, use `--diff`/verbose
   secret debugging, save a plaintext Secret manifest, or commit credentials.

6. Open **https://family.apps.ocp4.thekutlu.de** and sign in. The deployment
   command waits for the build and rollout, then checks the public HTTPS login
   page. You do not need Docker, a public image registry account, a GitHub
   repository, or a separately deployed PostgreSQL server for this demo.

`make deploy` creates resources only in `family` plus the backing PV's Retain
policy. It refuses to adopt an unrelated existing namespace. It **does not**
change AAP, Vault, cluster certificates, DNS, or other applications. Normal
parent-repository `make apply` deliberately does not select this project.
`make registry` is the separately gated exception: it configures a shared
cluster prerequisite as described above, and is never called by `make deploy`.

## How deployment works

[deploy.yml](deploy.yml) is the Ansible entry point. The declarative resources
are [infrastructure.yml.j2](openshift/infrastructure.yml.j2) and
[workload.yml.j2](openshift/workload.yml.j2).

1. Verify login, storage and namespace ownership.
2. Prompt for a password, hash it locally and generate a random signing key.
3. Store the hash, username and signing key in `Secret/family-auth`, with task
   output hidden. No plaintext password is stored by this project.
4. Upload an allowlisted application-only build context to an OpenShift
   BuildConfig. Local credentials and deployment files are not uploaded.
5. Build the image on the cluster from the official UBI Python image. Base tags
   are refreshed per build; production should pin and update reviewed digests.
   The application deployment uses the **resolved output image digest**.
6. Deploy one non-root, restricted-SCC-compatible instance, with a read-only
   root filesystem, a private ClusterIP Service and a 1Gi SQLite PVC.
7. Publish the exact hostname through an HTTPS Route using the existing default
   ingress certificate. HTTP redirects to HTTPS; no certificate key is copied.
8. Allow application ingress only from the OpenShift router namespace. The
   application itself has no outbound network access; builds are not selected
   by that policy.

The probe endpoints `/livez` and `/healthz` and CSS assets are intentionally
public and contain no private content. Home, task data and task mutations
require a login. Basic login throttling allows five attempts per minute across
the shared account, held in memory; this is **demo-grade**, not a distributed
anti-abuse system.

## Edit and redeploy

Edit [templates](templates/), [styles](static/style.css), or [app.py](app.py),
then run `make test && make deploy` from this directory. Enter the existing
password. Matching credentials and the signing key are preserved, and the PVC
is reused. Builds/redeploys briefly interrupt service (Recreate strategy).

The two task definitions are the `TASKS` tuple in [app.py](app.py). Keep IDs
stable to retain their historical completion rows. Old days remain stored but
are not shown; the demo has no history, task editor, assignees or reminders.

To **deliberately** change the shared login password, run:

```bash
make deploy ANSIBLE_ARGS='-e family_rotate_credentials=true'
```

Enter the new password at the prompt. This also rotates the signing key,
restarts the app and invalidates previous login sessions. Changing the shared
username in [config.yml](config.yml) also requires explicit rotation.

## Troubleshooting

```bash
oc -n family get builds,pods,pvc,route
oc -n family logs deployment/family-web --tail=50
oc -n family get events --sort-by=.lastTimestamp
```

- `Unauthorized`: refresh login using the explicit kubeconfig above.
- Failed build: inspect the latest `oc -n family logs build/family-web-N`.
  Registry/image pulls and Python package downloads require outbound access
  from build pods; never paste credentials into build arguments.
- Registry disabled: complete the explicit `make registry` prerequisite, or
  choose an external-registry design. `make deploy` fails early rather than
  silently reconfiguring cluster infrastructure.
- `Pending` PVC: check LVM provisioning and free space. Do not delete the PVC
  to solve a scheduling issue.
- Probe `400`: hostname in probe headers must match `FAMILY_HOSTNAME`.
- Route unavailable: wait for rollout and inspect Route admission/pod readiness.
- TLS failure: the default router certificate must cover the configured host.
  The playbook never disables verification. For a private installation CA,
  set `FAMILY_CLUSTER_CA` to a PEM bundle that trusts **both** API and Route.
- The deployment intentionally hides credential task details. A failure during
  credential preparation commonly means the password is shorter than 16
  characters or differs from the existing password; don't disable `no_log`.

The final HTTPS check proves reachability, not that the password was entered
correctly in your browser. App behavior is covered by the offline tests.

## Move to another GitHub repository

Copy **this entire directory**, including dotfiles, to the new repository root.
Commit the source/config only. The project already has its own Makefile,
Ansible configuration, dependency declarations, tests, Dockerfile and guide.
No paths point back at the parent repository. Moving Git repositories does
not move/delete live resources or data; redeploy with the same namespace and
existing password to keep using them.

Do **not** copy kubeconfigs, `.env`, databases, Vault initialization output or
exported Kubernetes Secrets into the new repo. There is intentionally no
automatic GitHub deployment credential or workflow yet.

## Limits and next steps

- This is a **demo with one shared account**, not the previously discussed
  Keycloak integration. No MFA, invitations or per-person audit trail yet.
  Keycloak/OIDC can replace local login later.
- Credentials currently live in an app-specific Kubernetes Secret, **not
  Vault**. VSO/Kubernetes-auth integration is not configured. This avoids
  claiming an integration that doesn't exist and keeps the demo independent.
- SQLite is suitable for this single-instance demo; don't increase replicas
  or put it on the lab NFS service. Use PostgreSQL for a larger application.
- Retain protects against automatic storage reclamation, **not** node/disk
  loss. There is no automated backup in this demo. Before storing real family
  data, take consistent SQLite backups with SQLite's backup API (not a blind
  copy of a live WAL database), encrypt them off-cluster and test restoration.
  Deleting the namespace still removes credentials and breaks the website;
  retained volumes require deliberate manual recovery.
- SNO, including authentication and storage, has no node-level HA.
- Configure quotas, monitoring, image scanning and a tested backup/restore
  process before relying on this website for important data.

## References

- [Flask security guidance](https://flask.palletsprojects.com/en/stable/web-security/)
- [OpenShift 4.22 persistent registry configuration](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/registry/setting-up-and-configuring-the-registry)
