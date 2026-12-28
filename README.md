# Flightdeck - Docker Compose Deployment System

A Docker-based deployment system for containerized services, with optional extra application catalogs. No manual administration — every deploy is push-based, resolved and applied entirely from GitHub Actions. Built with Traefik reverse proxy and automatic SSL certificate management.

## Key Features

- **Core Application Set** - Essential services for routing, auth, monitoring, automation, database access, error tracking, and analytics
- **Automatic SSL Certificates** - Let's Encrypt via HTTP challenge by default, or DNS-01 through a small set of supported providers, routed through Traefik
- **Modular Architecture** - Reusable docker-compose components for easy maintenance
- **Vault-based Configuration** - Each app's env is declared, encrypted, decrypted, and rendered per app - no server-side secrets handling
- **Persistent Data Management** - Organized storage with automatic backup-friendly structure
- **Database Integration** - PostgreSQL, Redis, MongoDB, TimescaleDB pre-configured
- **Health Checks** - Built-in health monitoring for all services

## Target Server Requirements

A target server needs only:

- **Docker** >= 20.10
- **Docker Compose** >= 2.0
- SSH access for the deploy key configured in that target's `ssh_private_key_secret`

A target that only exists for [`upgrade`](#upgrade) needs neither Docker nor Docker Compose.

An Ubuntu host opted into [`upgrade`](#upgrade) must run systemd, and the key must connect as `root`. A RouterOS host needs a user in the `full` group with the key imported.

## Automated Deploy

Deployment goes through the [`deploy`](.github/actions/deploy) composite action (documented in the GitHub Actions section below) wrapping [`deploy.py`](.github/actions/deploy/deploy.py) behind one input — `target-manifest`, a path to that target's own manifest file, which the action reads itself rather than receiving `hosts`/`app_refs`/`apps` already flattened. It runs as a step inside a job the caller already checked its own repository out for, so the action needs no checkout logic of its own.

The deploy is push-based and runs entirely on the GitHub Actions runner:

1. Resolve and download every release ref (app bundles, each app's encrypted env sources).
2. Merge the app bundles into a release tree.
3. Check each app's env sources for key collisions from the still-encrypted ciphertext (SOPS's dotenv output only encrypts values, so key names are readable without decryption) — scoped to that app's own sources, not across apps.
4. Decrypt each app's env with the target's private SOPS age key (a GitHub Secret) and write it straight into that app's `.env` in the release tree.
5. Render that app's `*.tpl` config files in place, next to its `docker-compose.yml`, using the decrypted values — the same substitution `envsubst` does, run here instead of on the host.
6. Write a `manifest.json` into the release tree — resolved `app_refs`/`env_refs` (the actual tag pulled, not `@latest`) and the desired app set, no secrets.
7. Push the finished release (real `.env`, already-rendered config, the manifest, one tarball) to each host over SSH. Before switching `current`, log into `ghcr.io` using the Actions run's own `GITHUB_TOKEN` (forwarded over the same SSH connection via stdin, scoped to a throwaway `DOCKER_CONFIG` directory removed once the pulls finish, rather than the host's default `~/.docker/config.json` - see below), compare the new desired app set against the previous release's `manifest.json` and `docker compose down` anything no longer desired, then switch the `current` symlink and, per app, run `docker compose pull`, correct the owners of its declared data paths (see [Data path owners](#data-path-owners)), and run `docker compose up -d`.

The `ghcr.io` login (step 7) only ever covers `ghcr.io` itself, not arbitrary private registries — it rides on the Actions run's own `GITHUB_TOKEN`, which is scoped to that one workflow run and only ever authenticates to GHCR, never a third-party registry. This is enough to pull a private image published from a *different* repository under the same org/user (e.g. an app whose own repo publishes `ghcr.io/<org>/<app>`, included in a target's `apps`), as long as that package's own **Package settings → Manage Actions access** grants read to this workflow's repository — `GITHUB_TOKEN` doesn't reach further than that by default. No separate registry credential ever needs to be minted, stored, or rotated as a GitHub Secret.

A plain `docker login` writes into the host's default `~/.docker/config.json`, which would leave the short-lived `GITHUB_TOKEN` sitting on disk after the run ends and silently replace whatever `ghcr.io` credential was already configured there. Both `deploy.py` and `renovate.py` avoid that by creating a throwaway directory (`mktemp -d` on the host) and pointing `DOCKER_CONFIG` at it for the login and the pull that follows, then removing it afterward - in a `finally` block, so it's cleaned up even if the pull itself fails. The host's own default Docker config is never touched.

What gets deployed — which app bundles, which apps actually run, and which encrypted env sources feed each one — is configured declaratively per target; see "Vaults And Targets" below for the manifest format.

## Project Structure

```text
flightdeck/
├── apps/                          # Application configurations
│   ├── traefik/                  # Reverse proxy & SSL
│   ├── common.yml               # Shared service definitions
│   ├── networks.yml             # Network configuration
│   ├── postgres-17.yml, postgres-18.yml   # PostgreSQL templates
│   ├── redis-7.yml, redis-8.yml           # Redis templates
│   ├── mongodb-8.yml, mysql-8.yml         # More database templates
│   ├── clickhouse-25.4.yml, clickhouse-26.5.yml, timescale-17.yml, paradedb-17.yml, pgvector-17.yml   # Analytics/search-oriented database templates
│   ├── gotenberg-8.yml           # Document conversion template
│   └── {app-name}/              # Each app directory
│       ├── docker-compose.yml   # App configuration
│       └── *.tpl                # Optional config file templates, rendered in place at deploy time
│
├── apps-data/                     # Persistent data on the target host, not in this repo
│   ├── traefik/                 # SSL certificates (acme.json)
│   ├── postgres/                # PostgreSQL data
│   └── {app-name}/              # Each app's data that must survive across releases
│
├── .github/
│   ├── actions/
│   │   ├── build-bundle/              # Build and upload a zip bundle from given paths
│   │   ├── build-apps-bundle/          # Build and upload an apps/ catalog bundle
│   │   ├── encrypt-env/                # Encrypt a target env and upload it to a release
│   │   ├── load-vaults-matrix/          # Read vaults/ into a workflow matrix, minimal shape validation
│   │   ├── load-targets-matrix/         # Same, but for targets/ specifically - validates the required shape
│   │   ├── deploy/                      # Push-based deploy against a target manifest (deploy.py + friends)
│   │   │   ├── deploy.py               # Deploy entrypoint (runs on the CI runner)
│   │   │   ├── resolve.py              # owner/repo@tag[:asset] release ref resolution/download
│   │   │   ├── collisions.py           # Ciphertext-based env key collision detection
│   │   │   ├── vault.py                # SOPS decryption
│   │   │   └── render.py               # envsubst-equivalent config template rendering
│   │   └── renovate/                    # Re-pull/recreate one-or-more apps' containers (renovate.py)
│   └── workflows/
│       ├── deploy.yml                  # Manual redeploy of every target
│       ├── renovate.yml                # Manual renovate of one-or-more apps across every matching target
│       └── release.yml                 # Release Please + publish Flightdeck assets + auto-deploy
│
├── vaults/                        # Encrypted env asset configurations, one per app
└── targets/                       # Deployment targets
```

## Core Applications

| Name | Purpose |
|------|---------|
| **traefik** | Reverse proxy & SSL |
| **cloudflared** | Optional Cloudflare Tunnel into traefik |
| **twofauth** | Two-factor auth manager |
| **gatus** | Status page & health checks |
| **beszel** | Server monitoring |
| **beszel-agent** | Beszel remote agent |
| **glitchtip** | Error tracking |
| **databasus** | Database management UI |
| **rybbit** | Web analytics |

This catalog is itself published as its own release asset (`flightdeck-apps.zip`), merged at deploy time like any other entry in `app_refs`. Additional apps can live in any other repo's own `apps/`-shaped catalog, published the same way, and merged in by listing its ref alongside flightdeck's own.

## Configuration

### Environment Variables

Every app's env comes from its own vault(s), declared in that target's manifest (see "Vaults And Targets" below). A vault declares the exact final variable names an app receives, mapped to GitHub Secret/Variable names - there is no server-side prefix filtering or shared root env file. Two apps' vaults can share a source secret (e.g. both mapping `DOMAIN`) without conflict, since each app ends up with its own separate `.env`.

Variable names inside a compose file are always bare, never prefixed with the app's own name - each compose file is already scoped to one app. Whether a name is "shared" or app-specific only matters on the vault side (whether more than one app's vault maps it). See `AGENTS.md` for the full naming convention.

### Network Architecture

- **traefik** - External network for reverse proxy communication
- **internal** - Isolated network for app-to-app communication
- **databases** - Dedicated network for database services (PostgreSQL, Redis, MongoDB)

`traefik` and `databases` are created on the target host by [`deploy.py`](.github/actions/deploy/deploy.py) (derived from `apps/networks.yml`'s `external: true` entries); `internal` is created by Docker Compose itself.

## Adding a New Application

### Step 1: Create App Directory

```bash
mkdir apps/{app-name}
```

### Step 2: Create `docker-compose.yml`

```yaml
# apps/myapp/docker-compose.yml
include:
  - ../networks.yml

x-environment: &environment
  MY_VAR: ${MY_VALUE}
  ANOTHER_VAR: value

services:
  myapp:
    image: myapp:latest
    extends:
      file: ../common.yml
      service: main
    expose:
      - 8080
    labels:
      - "traefik.http.services.${APP_NAME}.loadbalancer.server.port=8080"
    environment: *environment
    volumes:
      - ${DATA_DIR}/data:/data
```

**Important**: Always use the `x-environment` anchor pattern for environment variables. This ensures consistency and reduces duplication.

### Step 3: Wire It Into a Target

Add the app to whichever target's `apps` mapping should run it, and give it a vault declaring the env it needs (`MY_VALUE` in the example above) — see "Vaults And Targets" below. There is no local way to run an app outside of a real deploy; verify a new app definition by deploying it to a real (even if disposable) target.

## Troubleshooting

There's no manual administration path, so debugging means SSHing into the target host and using Docker Compose directly from the app's own folder — no wrapper needed, `apps/{app}/` is already a complete, ready-to-run Compose project:

```bash
cd apps/app-name
docker compose logs -f          # tail logs
docker compose config           # validate/inspect the resolved config
docker ps | grep app-name       # confirm it's running
```

A few things that don't fit that one-liner:

- **Networking**: `docker network ls` / `docker network inspect traefik` to check connectivity; `docker exec -it traefik wget -q --spider http://app-name` to test an app's reachability from inside the `traefik` network.
- **SSL**: Traefik creates `apps-data/traefik/acme.json` itself on first start, with the right permissions - check its logs if certificates aren't being issued.
- **DNS**: `nslookup app-name.domain.com` if the app resolves but isn't reachable.

## Additional Resources

- [AGENTS.md](AGENTS.md) - Technical documentation for AI agents and developers
- [RETIRED.md](RETIRED.md) - Apps removed from the active stack, and why

## Similar Services

Useful as a source of ready-made Docker Compose definitions when adding a new app to this catalog, or as a reference for how to structure one:

- [Dokploy](https://dokploy.com)
- [Runtipi](https://runtipi.io)
- [Coolify](https://coolify.io)
- [Portainer](https://www.portainer.io)

## GitHub Actions

This repository provides eight composite actions under `.github/actions/` (`build-bundle`, `build-apps-bundle`, `encrypt-env`, `load-vaults-matrix`, `load-targets-matrix`, `deploy`, `renovate`, and `upgrade`). A reusable workflow only pays for itself when the reused thing genuinely needs its own multiple jobs or job-level config (`permissions`, `concurrency`, etc.); `deploy`/`renovate`/`upgrade` are each a single job's worth of steps, and a composite action gets that for free without a `workflow_call` boundary's checkout/secrets ceremony (see [`deploy`](#deploy) below for what that ceremony would otherwise cost).

The one exception is `deploy.yml` itself: it also declares `workflow_call`, purely so `release.yml` can call it directly instead of duplicating its `load-targets`+`deploy` job pair — see "`deploy.yml`" below.

---

### Vaults And Targets

Files in `vaults/` describe encrypted env assets, one per app — pure secrets/config, no app selection. Files in `targets/` describe deployments, including which apps run and which vault(s) feed each one. The two collections are independent; a target links to encrypted assets explicitly through each app's own `env_refs`. Matching filenames are a convenience, not an implicit relationship.

`vaults/mainframe-traefik.yml`:

```yaml
asset: mainframe-traefik.sops.env
keys:
  - mainframe
env:
  HTTP_PORT: ${MAINFRAME_TRAEFIK_HTTP_PORT}
```

`vaults/mainframe-rybbit.yml`:

```yaml
asset: mainframe-rybbit.sops.env
keys:
  - mainframe
env:
  DOMAIN: ${MAINFRAME_DOMAIN}
  DISABLE_SIGNUP: true
```

`targets/mainframe.yml`:

```yaml
app_refs:
  - rubykatzen/flightdeck@latest
  - owner/extra-apps@latest
apps:
  traefik:
    env_refs:
      - owner/config@latest:mainframe-traefik.sops.env
  rybbit:
    env_refs:
      - owner/config@latest:mainframe-rybbit.sops.env
  beszel: {}                                        # no vault-sourced env at all
hosts:
  - deploy@app1.example.com
  - deploy@app2.example.com
path: ~/flightdeck                                # optional, default shown
ssh_private_key_secret: DEPLOY_SSH_PRIVATE_KEY
sops_age_key_secret: MAINFRAME_AGE_PRIVATE_KEY
```

`ssh_private_key_secret`/`sops_age_key_secret` are GitHub Secret *names*, never the credential values themselves - the `_secret` suffix says so explicitly, since a flat field like `sops_age_key` could otherwise read as the key material itself. `sops_age_key_secret` names the GitHub Secret holding this target's *private* age key - the one used to decrypt its vaults, matching the public key in `keys/<target>.pub` used to encrypt them. Tailscale credentials live outside the target manifest entirely (`vars.TAILSCALE_OAUTH_CLIENT_ID`/`secrets.TAILSCALE_OAUTH_SECRET`, referenced directly by the workflows below) since the tailnet is shared infrastructure, not something that varies per target.

`app_refs` and `hosts` are YAML arrays; `apps` is a mapping from app name to that app's own `env_refs` array. Each host is either an SSH `user@host` string or an object whose `address` holds that string; the object form also takes `os` and `reboot_at`, which opt the host into [`upgrade`](#upgrade), and `via`, an SSH jump host for a device the runner cannot reach directly. `deploy` and `renovate` honour `via` and otherwise only use the address. A target that exists only to be upgraded (routers, say) omits `app_refs`, `apps` and `sops_age_key_secret`, and `deploy`/`renovate` skip it. `app_refs` must list at least one app bundle — flightdeck's own `apps/` catalog is just another entry, not implicit. `env_refs` is optional — omit it (or leave it `[]`) for an app that genuinely needs zero vault-sourced values (e.g. `beszel` above); it still gets a `.env` with `APP_NAME`/`DATA_DIR`, just no vault is fetched or decrypted for it. Don't create a vault manifest with an empty `env:` just to satisfy this field - there's nothing to encrypt, so there's nothing to gain from one. When `env_refs` is given, it must be non-empty; [`deploy.py`](.github/actions/deploy/deploy.py) decrypts and concatenates all of an app's sources into that app's own `.env` on the runner, failing loud on any key collision — but only within that one app's own sources. Two different apps' vaults sharing a key (e.g. both declaring `DOMAIN`) is expected, since each app gets a separate `.env`.

A vault manifest's `env:` value is either `${NAME}` (a reference — look up the GitHub Secret/Variable named `NAME`) or a bare literal (any other value, used as-is with no lookup at all — see `DISABLE_SIGNUP: true` above). Use a literal for a value that's fixed for this target but isn't a secret and doesn't need a GitHub Secret/Variable to exist just to hold it.

[`load-vaults-matrix`](.github/actions/load-vaults-matrix) reads every file in `vaults/` into a matrix, checking only that `asset`/`keys`/`env` are present and non-empty — `encrypt-env` still re-parses and fully validates its own manifest from `manifest` (field-level shape: name patterns, source references, and so on; see "`encrypt-env`" below). Targets go through the more specific [`load-targets-matrix`](.github/actions/load-targets-matrix) instead, which validates the shape above (`hosts` and `ssh_private_key_secret` always required; `app_refs`, `apps` and `sops_age_key_secret` required together unless every host is upgrade-only) the same way. Either way, a structurally broken manifest fails here, before it ever reaches a checkout+dependency-install on a different job entirely. The workflows calling the [`deploy`](#deploy)/[`renovate`](#renovate) actions then pull `matrix.ssh_private_key_secret`/`matrix.sops_age_key_secret` directly, to resolve actual secret values by name.

---

### `encrypt-env`

Renders an encryption config from GitHub Secrets/Variables, encrypts it with SOPS age recipients, and uploads `.sops.env` to an existing GitHub Release. Release creation remains the calling workflow's responsibility.

```yaml
- uses: rubykatzen/flightdeck/.github/actions/encrypt-env@main
  with:
    manifest: vaults/mainframe-traefik.yml           # required
    keys-directory: keys                           # default: keys
    release-tag: latest                            # required, must already exist
    release-repo: ""                               # default: current repository
    token: ${{ secrets.GITHUB_TOKEN }}             # required
  env:
    GITHUB_SECRETS_JSON: ${{ toJson(secrets) }}
    GITHUB_VARS_JSON: ${{ toJson(vars) }}
```

Requires `contents: write` permission on the calling job.

**Manifest format:**

```yaml
asset: mainframe-traefik.sops.env
keys:
  - mainframe
env:
  HTTP_PORT: ${MAINFRAME_TRAEFIK_HTTP_PORT}   # output name: ${GitHub Secret/Variable name}
  DISABLE_SIGNUP: true                        # output name: literal value, no lookup
```

Secrets take precedence over Variables when both contain the same `${...}` reference. Every reference must resolve to an existing Secret or Variable, or the action fails; literals never fail this way since there's nothing to look up.

---

### `build-bundle`

Builds a zip archive from caller-selected paths, rejects runtime state and env files, and uploads it to an existing GitHub Release. `paths` and `bundle-name` are required — this is a generic, reusable primitive (`build-apps-bundle` below is the only current caller).

<!-- x-release-please-start-version -->

```yaml
steps:
  - uses: actions/checkout@v7
    with:
      ref: v1.14.0
  - uses: rubykatzen/flightdeck/.github/actions/build-bundle@v1.14.0
    with:
      paths: apps
      bundle-name: flightdeck-apps.zip
      release-tag: v1.14.0
      token: ${{ secrets.GITHUB_TOKEN }}
```

<!-- x-release-please-end -->

Requires `contents: write` permission on the calling job.

---

### `build-apps-bundle`

A thin defaults wrapper around `build-bundle`: `paths` defaults to `apps`, `bundle-name` defaults to `flightdeck-apps.zip`. The same action publishes flightdeck's own `apps/` catalog and any consumer repository's own app bundle.

<!-- x-release-please-start-version -->

```yaml
steps:
  - uses: actions/checkout@v7
    with:
      ref: v1.14.0
  - uses: rubykatzen/flightdeck/.github/actions/build-apps-bundle@v1.14.0
    with:
      release-tag: v1.14.0
      token: ${{ secrets.GITHUB_TOKEN }}
```

<!-- x-release-please-end -->

Requires `contents: write` permission on the calling job. `flightdeck-apps.zip` is the default asset name an `app_refs` entry resolves to when it doesn't specify an explicit `:asset-name` suffix; override `bundle-name` and use that suffix when publishing under a different filename.

---

### `deploy`

Runs [`deploy.py`](.github/actions/deploy/deploy.py) against a target manifest already present in the caller's own checkout. Intended to be used from a private consumer repository that owns both the config and secrets side (a `targets/*.yml` manifest shaped like the one above, the SSH key, encrypted `.sops.env` releases, the age private key, etc.) — this repository does not hold any deploy secrets itself. That manifest's `apps.<name>.env_refs` entries typically reference that same calling repository via `${{ github.repository }}`, since it's both the config and secrets source.

This used to be a `workflow_call` reusable workflow (`deploy-shared.yml`), which needed its own second `checkout` (`repository: job.workflow_repository, ref: job.workflow_sha`) just to get *this* repository's own `deploy.py` onto the runner, and a `target-manifest-ref` input to keep that checkout's ref in sync with whatever ref the caller had already resolved its matrix from. As a composite action, neither problem exists: `deploy.py` comes along automatically via `$GITHUB_ACTION_PATH` whenever this is referenced as `owner/repo/.github/actions/deploy@ref`, and `target-manifest` is just read from whatever the caller's own preceding `actions/checkout` step already put on disk — no second checkout, no ref to keep in sync, because there's only ever one checkout to begin with.

The interface is a single path, not flattened deploy vocabulary — the caller never re-serializes its target's `hosts`/`app_refs`/`apps`/`path` through `toJson(...)`, and `deploy.py` never receives them as separate fields; it parses and validates the manifest itself. `sops-age-key`/`ssh-private-key` are the two things that genuinely can't live in that file - secret *values*, resolved by the caller from the manifest's own `sops_age_key_secret`/`ssh_private_key_secret` fields (GitHub Secret *names*) and passed in directly. The action then resolves and downloads every ref, decrypts and renders each app's env and config, merges the release, and pushes the finished result to each host over SSH — see "Automated Deploy" above for the full sequence.

Tailscale is optional, not a dependency of this action: set `tailscale-oauth-client-id` (and the matching `tailscale-oauth-secret`) to have the runner join a tailnet as an ephemeral node before deploying. Leave both unset to skip that step entirely — e.g. when the job already runs on a self-hosted runner with network access to the hosts, or reaches them some other way.

The action prepares a successful deploy notification as its `telegram-message` output. It never sends the message or receives Telegram credentials; the caller's following step owns delivery. Unlike `renovate`, a deploy doesn't need a "did anything actually change" check: reaching that step already means a real deploy just landed, so the caller notifies unconditionally (the step simply never runs if `deploy` failed).

<!-- x-release-please-start-version -->

```yaml
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: rubykatzen/flightdeck/.github/actions/deploy@v1.14.0
        id: deploy
        with:
          target-manifest: targets/mainframe.yml                          # required, path in this repository
          ssh-private-key: ${{ secrets.DEPLOY_SSH_PRIVATE_KEY }}
          sops-age-key: ${{ secrets.MAINFRAME_AGE_PRIVATE_KEY }}
          github-token: ${{ secrets.GITHUB_TOKEN }}
          # tailscale-oauth-client-id: ${{ vars.TAILSCALE_OAUTH_CLIENT_ID }}  # optional, default: unset (skip joining a tailnet)
          # tailscale-oauth-secret: ${{ secrets.TAILSCALE_OAUTH_SECRET }}    # required only if tailscale-oauth-client-id is set
          # tailscale-tags: tag:ci                                          # default: tag:ci
      - name: Notify Telegram
        uses: rubykatzen/baseline/.github/actions/send-telegram-message@v1.14.0
        with:
          message: ${{ steps.deploy.outputs.telegram-message }}
          telegram-bot-token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          telegram-chat-id: ${{ vars.TELEGRAM_CHAT_ID }}
          parse-mode: MarkdownV2
```

<!-- x-release-please-end -->

The `@v1.14.0` pin on the `uses:` line only controls which ref this action's own code runs at. `target-manifest`'s own `app_refs` entries are separate and don't have to match it. <!-- x-release-please-version -->

#### Data path owners

A container that does not run as root cannot write to a data directory the deploy has just created. An app lists such paths in its `docker-compose.yml`, relative to its `DATA_DIR`, with a numeric `uid:gid`:

```yaml
x-flightdeck:
  data_dir:
    chown:
      config: "1000:1000"
      data: "${PUID}:${PGID}"
```

The deploy creates missing directories with that owner. If an existing path has another owner, it stops the app, changes the path with everything in it, and starts the app again; otherwise nothing is touched and the app keeps running. This needs an SSH user allowed to change owners, normally `root`; it is tested with GNU coreutils and uutils 0.10 on the host. If the change fails, the app stays stopped: deploy again before the nightly [`renovate`](#renovate), which does not check owners and would start the app on partly changed files. An invalid section fails the deploy before the running release is replaced. The full rules are in `AGENTS.md`, "Data Path Owners".

#### `deploy.yml`

This repository's own `deploy.yml` is the manual-redeploy entry point shown above (`workflow_dispatch`, no inputs — it always redeploys every target in `targets/`), but it also declares `on.workflow_call` with no inputs of its own, purely so `release.yml` can call it directly instead of duplicating its `load-targets`+`deploy` job pair:

```yaml
jobs:
  deploy:
    needs: [release, upload-apps, encrypt]
    if: needs.release.outputs.release_created == 'true'
    uses: $/.github/workflows/deploy.yml
    secrets: inherit
```

`secrets: inherit` is safe here specifically because both workflows live in this same repository — `deploy.yml` already has native access to every one of this repository's own secrets when triggered directly, so inheriting them from `release.yml` (also this repository) doesn't actually broaden anything. This is the one narrow case where `secrets: inherit`'s same-organization restriction (see [`renovate`](#renovate) below) isn't a concern at all, since there's no organization boundary being crossed in the first place. The trade-off: `release.yml`'s deploy no longer includes the release tag in its Telegram message, since `deploy.yml`'s own generic "`{target}` updated" text doesn't know it - not worth reintroducing an input and a conditional `format(...)` expression just to preserve that one detail.

---

### `renovate`

Re-pulls and recreates one-or-more apps' containers on a target already present in the caller's own checkout, without touching versions — no new app bundle, no new vault-sourced env, no rebuilt release tree. Just `docker compose pull && docker compose up -d` per requested app, against its already-current release, on each of the target's hosts. Sibling to [`deploy`](#deploy), same checkout-free shape, deliberately narrower job.

`apps` is a JSON array, so one run can renovate several apps at once (e.g. `["traefik","rybbit"]`) — pass a single-element array for the one-app case, or an empty array for every app the target runs. Not every target runs every requested app; [`renovate.py`](.github/actions/renovate/renovate.py) decides that itself from the target manifest's own `apps` mapping and simply does nothing — never opening an SSH connection — if none of the requested apps are present there.

`github-token` is optional here (unlike [`deploy`](#deploy), where it's required for resolving release refs) — `renovate.py` never downloads anything, so it only exists to forward `GITHUB_TOKEN` to the host for a `ghcr.io` login before `docker compose pull`, same rationale as `deploy`'s own login step above. Leave it unset if every renovated app's image is public.

It never touches `app_refs`/`env_refs`, never re-decrypts a vault, never rebuilds the release tree; it just picks up a new image behind an existing tag. To tell whether a host's image actually changed (rather than the pull being a no-op), it compares `docker compose images -q` output before and after the pull, and exposes `updated`/`updated-hosts`/`updated-items`/`target-name` (derived from the manifest's own filename) as action outputs. `updated-items` is a JSON array of `{app, host}` objects for structured consumers such as notification formatters; `updated-hosts` retains the original comma-separated `app@host` representation for compatibility.

The action prepares a host-grouped notification as its `telegram-message` output only when something changed. It never sends the message or receives Telegram credentials; `renovate.yml` below owns delivery in a separate step. A different caller can wire up another channel, or none at all, without forking the action.

```yaml
jobs:
  renovate:
    needs: load-targets
    if: needs.load-targets.outputs.count != '0'
    strategy:
      matrix: ${{ fromJson(needs.load-targets.outputs.matrix) }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: rubykatzen/flightdeck/.github/actions/renovate@v0.11.0
        id: renovate
        with:
          apps: ${{ inputs.apps || '[]' }}             # JSON array, e.g. '["traefik","rybbit"]'; '[]' on the nightly cron run
          target-manifest: ${{ matrix.manifest }}
          ssh-private-key: ${{ secrets[matrix.ssh_private_key_secret] }}
          github-token: ${{ secrets.GITHUB_TOKEN }}        # optional, default: unset (skip ghcr.io login)
          # tailscale-oauth-client-id: ${{ vars.TAILSCALE_OAUTH_CLIENT_ID }}
          # tailscale-oauth-secret: ${{ secrets.TAILSCALE_OAUTH_SECRET }}
      - name: Notify Telegram
        if: steps.renovate.outputs.updated == 'true'
        uses: rubykatzen/baseline/.github/actions/send-telegram-message@v0.17.0
        with:
          message: ${{ steps.renovate.outputs.telegram-message }}
          telegram-bot-token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          telegram-chat-id: ${{ vars.TELEGRAM_CHAT_ID }}
          parse-mode: MarkdownV2
```

`renovate.yml` also runs on a nightly `schedule` (`0 3 * * *`), with `apps` defaulting to `[]` — a cron trigger can't supply `workflow_dispatch` inputs at all, so the empty-array-means-everything behavior above exists specifically to give the scheduled run something to pass.

**Known gap:** if none of the requested `apps` match any target at all (a typo, say), every matrix job just does nothing and the whole run still reports success — there's no cheap way to fail loudly on "zero matches across the board" without a job that waits on the whole matrix and inspects its results.

---

### `upgrade`

Upgrades the operating system of each opted-in host of a target (Ubuntu or MikroTik RouterOS) and, when a host needs a reboot afterwards, schedules it for that host's `reboot_at` time. Sibling to [`renovate`](#renovate), same checkout-free shape, but it never touches apps, releases, or vaults. See the [action's README](.github/actions/upgrade/README.md) for the full behaviour.

A host opts in by being an object with `os` and `reboot_at`; plain strings are skipped, so upgrading is opt-in:

```yaml
hosts:
  - address: root@app1.example.com
    os: ubuntu
    reboot_at: "03:30"                            # the host's own clock, quoted
  - address: root@app2.example.com
    os: ubuntu
    reboot_at: "05:00 Europe/Berlin"              # in that IANA time zone
  - deploy@app3.example.com                       # deploy and renovate only
```

A separate target can hold devices that only get upgraded, reached through a jump host:

```yaml
hosts:
  - address: admin@192.168.88.1
    os: routeros
    reboot_at: "04:00"
    via: root@100.75.53.13                        # SSH jump host
ssh_private_key_secret: ROUTERS_SSH_PRIVATE_KEY   # no app_refs, apps or sops_age_key_secret
```

On RouterOS the action downloads the newest version from the router's configured update channel and adds a one-shot `/system scheduler` entry that reboots at `reboot_at`, which installs it. Once RouterOS is current, a lagging RouterBOOT firmware is written by the next night's scheduled entry right before its reboot, so a new version takes two nights and a router reboots at most once a night.

Installing and rebooting are deliberately separate. GitHub does not guarantee when a scheduled workflow starts, so packages are installed whenever the run happens (`apt-get full-upgrade`, changed configuration files keep the installed version), and `shutdown -r <reboot_at>` on the host takes care of the reboot. The apt run is started as a transient systemd unit, so it survives the SSH connection dropping while Tailscale or OpenSSH is upgraded, and waits for the dpkg lock that `unattended-upgrades` may hold. Policy is rolling release: no backups, held packages or per-package exceptions.

```yaml
jobs:
  upgrade:
    needs: load-targets
    if: needs.load-targets.outputs.count != '0'
    strategy:
      fail-fast: false
      matrix: ${{ fromJson(needs.load-targets.outputs.matrix) }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: rubykatzen/flightdeck/.github/actions/upgrade@main
        id: upgrade
        with:
          target-manifest: ${{ matrix.manifest }}
          ssh-private-key: ${{ secrets[matrix.ssh_private_key_secret] }}
          # tailscale-oauth-client-id: ${{ vars.TAILSCALE_OAUTH_CLIENT_ID }}
          # tailscale-oauth-secret: ${{ secrets.TAILSCALE_OAUTH_SECRET }}
      - name: Notify Telegram
        if: ${{ !cancelled() && steps.upgrade.outputs.telegram-message != '' }}
        uses: rubykatzen/baseline/.github/actions/send-telegram-message@v0.19.1
        with:
          message: ${{ steps.upgrade.outputs.telegram-message }}
          telegram-bot-token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          telegram-chat-id: ${{ vars.TELEGRAM_CHAT_ID }}
          parse-mode: MarkdownV2
```

The action prepares `telegram-message` only when a host changed packages, has a reboot scheduled or failed; a pending reboot from an earlier run is reported again until it happens. It fails the run when a host is unreachable or its upgrade fails, after attempting every other host, names the failed hosts in the message, and still writes outputs for the hosts that succeeded, which is why the notification step checks `!cancelled()` rather than relying on the default `success()`.

`upgrade.yml` runs this daily at `0 1 * * *` UTC and on `workflow_dispatch`.

## License

Flightdeck is released under the [MIT License](LICENSE).
