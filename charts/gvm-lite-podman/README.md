# Standalone Lite with Podman

This chart renders **one installation on one Linux host**. Helm does not install a release or manage upgrades.
Each saved file contains one Pod and, where needed, its ConfigMap. Use the same files with the helper or
with Quadlet, not both at once. For a cluster use [gvm-lite-stack](../../README.md) instead.

**Validation status:** experimental. Target Linux x86-64, local Podman ≥5.4.2 with Netavark and Aardvark DNS,
Helm 3.19.3, Python ≥3.10 and PyYAML 6.0.3. The rootful runtime CI fixture exercises PostgreSQL, DNS, private Redis and
synthetic readiness responses, not the full application. This does not certify rootless or rootful scanner operation.
Complete the acceptance checks below with your image set, network, storage and SELinux policy before using real data.

## 1. Prepare a host

The chart defaults to `runtimeMode: rootful`. For the examples below, enter an administrator shell (for
example, `sudo -i` on an authorized host), then change to a trusted, administrator-owned checkout. Run
Podman, secret creation and the helper from that same local rootful context for the **entire release**.
Do not use a remote Podman socket. Install PyYAML for the helper's interpreter, including under systemd.
Provide sufficient local disk for PostgreSQL, feeds and exports.

To retain an existing rootless installation, set `runtimeMode: rootless` in `site.yaml` before rendering and
use the same dedicated unprivileged account with subordinate UID/GID ranges, without `sudo`.

The runtime setting is a **guard**, not an elevation mechanism. Helm only renders labels. The matching `lite-podman`
helper checks the local engine's reported mode before looking up pods, touching secrets, starting, checking
readiness or stopping a release. Mixed or missing labels fail closed. Direct Podman commands bypass the
helper. Older renders without runtime labels require their original saved helper, including for shutdown.
Changing modes is a separate migration: identically named networks, secrets and volumes in different stores
are not the same resources. Back up the database, exports and credentials (including the original encryption
key), stop the old release with its matching helper, and recreate the network and secrets and restore the data
in the new store. Never assume an empty store means a previous installation has been removed.

A rootful context is not `privileged: true`. No container permissions, users, networks or commands change
between profiles. Keep rootful helpers, manifests, units and all parent directories under administrator
control and protected from writes by unprivileged users. Do not trust a render from a user-writable location.
The existing scanner compatibility entrypoint is unchanged. Passing the runtime guard and catalog check
does **not** establish host coverage, scanner feature support or availability of optional dependencies.

Review [the pinned image set](values.yaml) and its provenance before starting. The default snapshots of the
repositories used by the Kubernetes chart are **not** a claim of current production support. The API and UI
correspond to v0.30.0 and v0.26.0, the renderer to v0.4.2, and the DB to PostgreSQL 17 Alpine. Override
`images.*` with fully qualified `registry/path@sha256:…` references for an approved build. Validate the image
entrypoints, user IDs, mount layout and health paths together when changing digests.

```sh
umask 077
chart=charts/gvm-lite-podman
ctl=./scripts/lite-podman
release=lite
out="$HOME/lite-releases/v1"
podman info --format '{{.Host.ServiceIsRemote}} {{.Host.NetworkBackend}} {{.Host.Security.Rootless}}'
```

Confirm `false netavark false` for the default rootful deployment (or `false netavark true` for explicit rootless).

```sh
mkdir -p "$HOME/lite-releases"
mkdir "$out"  # new, empty directory for each version
cp "$chart/values-example.yaml" "$out/site.yaml"
helm template "$release" "$chart" -f "$out/site.yaml" --output-dir "$out"
files="$out/gvm-lite-podman/templates"
podman network create --driver bridge "$release-net"
```

The examples use `lite` and UI port **18080** (chart default **30080**). Use a unique release name, 2–40 lower-case
letters/digits/hyphens starting with a letter, and a dedicated DNS-enabled `<release>-net`. Do not reuse the
prefix of existing pods, secrets or volumes. Do not render on top of an old directory. Inspect the saved YAML;
only operate trusted, immutable renders. Use a different UI port and bridge for a second installation.

## 2. Supply secrets outside Helm

Before first use, generate independent credentials in a secret manager and securely back them up. For each JWT
secret and the credential encryption key use a separate base64-encoded 32-byte random value. Retain the exact
credential key for the life of the encrypted data; never regenerate it during upgrade. For the local DB, use
different high-entropy passwords for `postgres` (bootstrap) and `gvmd` (application). The admin password is for
initialization; change it after the first login. Changing the secret alone does not rotate an existing DB role.

The helper expects **JSON with `stringData`**, not a bare password. These names are for `lite`. From a terminal,
paste each value at the hidden prompt. This creates secrets without writing values to Helm, shell history or disk
outside Podman's secret store. Never enable shell tracing or publish inspect output: `secretKeyRef` becomes a
container environment variable. Protect the account and its storage accordingly.

```sh
python3 - <<'PY'
import getpass, json, subprocess
for name, keys in {
    'lite-postgres': ['POSTGRES_PASSWORD'],  # omit for an external DB
    'lite-db-password': ['DB_PASSWORD'],
    'lite-api-keys': ['ADMIN_PASSWORD', 'JWT_SECRET', 'CREDENTIAL_ENCRYPTION_KEY'],
    'lite-renderer-key': ['GVMR_JWT_SECRET'],
}.items():
    data = {key: getpass.getpass(key + ': ') for key in keys}
    if not all(data.values()):
        raise SystemExit('Empty value; refusing to create ' + name)
    subprocess.run(['podman', 'secret', 'create', name, '-'], check=True,
                   input=json.dumps({'stringData': data}), text=True)
PY
```

**External database instead:** provide an existing application-owned database and `externalDatabase.host`,
`port`, `user`, `database` in `site.yaml`. This omits `postgres.yaml`. The bundled API digest does not implement
the required TLS settings. Supply a different pinned API image, prove both its `/migrate` and `/api` reject
untrusted roots and wrong hostnames with `DB_SSLMODE=verify-full`, `DB_SSLROOTCERT=system`, then attest that
check with `externalDatabase.verifiedTLS: true`. The chart rejects the known incompatible digest. Do not
switch an existing DB to this mode without a planned data migration.

## 3. Start and verify

```sh
"$ctl" preflight "$files"
"$ctl" up "$files" --timeout 1800
podman pod ps
podman logs lite-api-api
"$ctl" ready "$files"
curl -fsS http://127.0.0.1:18080/healthz
```

`up` runs `podman kube play --network lite-net "$files/postgres.yaml"` for the local DB, then plays `feed.yaml`,
`scanner.yaml`, `renderer.yaml`, `api.yaml` and `ui.yaml` in order. It checks a TCP login as the DB owner, the feed
marker plus readable data as UID 100 / GID 999, both internal `/health/ready` endpoints, a nonempty scanner
`/vts` JSON list of string IDs (32 MiB maximum), the API documentation after a successful migration, and the UI
proxy to that endpoint. The API can fall back to the scanner when optional VT metadata is absent. The timeout
applies **per stage**; initial sync can take considerably longer.
A missing secret, an unavailable dependency or a failed migration must not advance startup.

Check `podman logs lite-<role>-<role>` for a failed stage. After a slow sync, repeat `up` with the same files to
resume: existing matching pods are checked, not replaced. For a failed/exited pod, correct the cause, `down`
with the saved files and start again. A failed first database initialization may leave partial data; inspect and
restore it rather than assuming the image will rerun its init scripts. Never delete its volume to force a retry.

- DNS uses `lite-db`, `lite-scanner`, `lite-renderer` and `lite-api` on the private bridge. Only the UI is published,
  on IPv4 loopback. Use an authenticated HTTPS reverse proxy, enable `secureCookies` and retain same-origin `/api/`
  and `/auth/` routing for remote access. Recreate or reload the UI proxy after changing the API's address;
  the pinned Nginx template resolves its upstream at startup.
- There is no Kubernetes API, service account, discovery RBAC, host network, privileged mode or Podman socket.
  `RUNNING_ENV=docker` selects non-cluster behavior. Lite application authorization is unchanged. No extra
  network capabilities are granted; verify image compatibility instead of escalating privileges on failure.
- Named volumes are created on first use. `lite-postgres-data` and `lite-exports` are durable. Only feed sync writes
  `lite-plugins`, `lite-notus` and `lite-gvm`. Consumers mount them read-only with group 999. Initialization uses
  container root to prepare ownership; the API runs as UID 100, renderer as 10001. The renderer work directory is
  disposable. Do not disable SELinux or relabel arbitrary host directories to resolve a mount error.

### Scanner startup and isolation

Podman can turn `emptyDir` names into shared local volumes, even on different networks. The Redis and OSPD
mounts are therefore named `<release>-redis-runtime` and `<release>-ospd-runtime`. Never share them with
another installation or test. Redis has no TCP listener or persistent database. The pinned image's
[compatibility entrypoint](files/scanner-start.sh) starts Redis as `gvm` (1000:1000) and requires a successful
socket PING as that user before launching the service. The scanner image requests file capabilities outside
the rootless bounding set. The entrypoint removes only that known pair in the container's writable layer;
it grants no capabilities. Readiness verifies catalog availability, not a completed scan or raw packet support.

This override applies only to the pinned digest (including mirrors). A different digest keeps its own
entrypoint and must supply compatible startup, socket permissions and HTTP endpoints for the selected runtime.
Prefer an image with native support and retire the workaround when changing the pin. On upgrade from 0.1.0, stop
with the **old** saved render, then use a fresh render and matching helper. Existing pods do not change
mounts in place. Do not delete or reuse the old unscoped `redis` or `ospd` volumes: another pod may own them.

## Optional boot supervision

Unit generation is offline. Each generated unit checks the saved runtime mode at startup via `ExecStartPre`.

First stop manual pods with `"$ctl" down "$files"`. For a **new** installation with no colliding unit names,
keep the helper and render at stable absolute paths. For rootful Podman, use system Quadlet units and keep the
helper, render and unit paths administrator-owned. Install only reviewed units; Quadlet uses `--replace`.

```sh
"$ctl" quadlet "$files" --output "$out/units" --timeout 1800
mkdir -p /etc/containers/systemd
cp -n "$out/units/"*.kube /etc/containers/systemd/
systemctl daemon-reload
systemctl start lite-ui.service
systemctl status lite-ui.service
```

For an explicit rootless deployment instead, install into `$HOME/.config/containers/systemd/` and use
`systemctl --user`. Ask the administrator about user lingering if startup before login is required.

Each unit uses the local bridge, orders dependencies and runs the same bounded checks in `ExecStartPost`.
Pod restart policy is `Never`; systemd owns restarts. `[Install]` pulls units into the default target. Stop the release's units
before changing them. Back up the old set, replace only those files (including retiring any obsolete DB unit),
reload and restart. If a dependency times out, recover it and restart `lite-ui.service` to pull its dependencies in.

## Stop, upgrade and restore

1. Stop writes and save a tested DB backup, exports, current image digests, manifests and helper version. Securely
   escrow all credentials **separately**. For manual mode stop with `"$ctl" down "$files"` in reverse dependency
   order. For Quadlet stop the specific units instead. Normal shutdown retains data and credentials.
2. Render the upgrade in a fresh directory, check the diff and run preflight. Start with the same release name
   after the old pods have stopped. Never run two managers on a database. Treat PostgreSQL major changes as a
   separate database migration, not a tag update.
3. If verification fails, stop the new version using its own saved files. Restore a consistent backup if migrations
   are incompatible, then start the saved version with its matching secrets. Do not attempt a blind schema downgrade.
4. Uninstall removes only the release's pods and optional units. **Purge is separate:** inventory release-owned
   volumes, ConfigMap volumes, network and secrets, verify backups and obtain explicit approval before deleting
   any of them. Never use `kube down --force` in the normal lifecycle.

## Acceptance on a disposable Linux VM

`make check` covers both charts. Run `python3 scripts/test-podman-runtime.py --disposable-vm` as root on the
disposable VM. It tests the actual
PostgreSQL render, DNS, secrets and persistence. It also probes synthetic HTTP responses and runs two
networkless Redis fixtures with the pinned image and chart entrypoint, substituting a test process for
`openvasd` and omitting feed mounts. It recreates one while checking the other. Discard the VM and all
fixture state. For a release, also record versions and results of these checks with real images:

- [ ] Start from an empty host with SELinux enforcing. Verify only loopback UI is published, login works, the
      feed is readable, scanner health succeeds without a cluster token and a fixture report renders. No live scan is needed.
- [ ] Withhold a secret, delay the feed, and make the DB unavailable separately. Confirm the affected stage
      fails within its timeout, names the dependency, leaks no credentials and later resumes safely.
- [ ] Check shared-volume permissions, Redis socket availability and retained data after restart, Quadlet reboot,
      upgrade and a backup-based rollback. Verify an existing encrypted record is still usable.
