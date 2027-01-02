# Flightdeck - Docker Compose Deployment System

Flightdeck deploys Docker Compose apps to your own servers from GitHub Actions. It combines a catalog of ready-made apps, Traefik with automatic SSL certificates, and a set of composite actions that encrypt configuration, deploy it over SSH, and keep images and hosts up to date. There is no manual administration: every change reaches a server through a workflow.

## Key Features

- **App catalog** - routing, monitoring, status pages, error tracking, analytics, and more, extendable with catalogs from other repositories
- **Automatic SSL certificates** - Let's Encrypt through a DNS-01 challenge, handled by Traefik
- **Encrypted configuration** - each app's env is encrypted with SOPS and decrypted only on the GitHub Actions runner; the app receives a plain `.env` readable only by the deploy user
- **Atomic releases** - a release is prepared completely before a server switches to it
- **Shared templates** - versioned PostgreSQL, MySQL, MongoDB, ClickHouse, TimescaleDB, Redis, and Gotenberg services
- **Unattended updates** - nightly image updates and opt-in operating system upgrades

## Scope

Flightdeck covers how software gets to a server and runs there: building, configuring, deploying, and updating Docker apps. A workflow belongs here if it makes sense only for repositories that build or deploy such apps.

Linting, GitHub settings, shared files, and notification tooling that any repository can use belong in [Baseline](https://github.com/rubykatzen/baseline). Flightdeck uses Baseline, never the other way around.

## Target Server Requirements

- Docker 20.10 or later
- Docker Compose 2.20.3 or later, needed for the `include` directive
- SSH access for the deploy key, as a user that can run Docker. Apps that declare [data path owners](.github/actions/deploy/README.md#data-path-owners) also need that user to be allowed to change file owners, normally `root`.
- A domain whose DNS is hosted by a provider supported by the catalog's Traefik app: Cloudflare, DigitalOcean, Hetzner, Linode, or Selectel

A host that is only [upgraded](.github/actions/upgrade/README.md) needs neither Docker nor a domain; that action has its own requirements.

## Getting Started

Deployments are described in a repository of your own, which holds the manifests, the public keys, and the GitHub Secrets. This repository deploys itself the same way, so its [`targets/`](targets), [`vaults/`](vaults), [`keys/`](keys), and [workflows](.github/workflows) serve as a working example.

1. Generate an age key pair with `age-keygen`. Commit the public key as `keys/<name>.pub` and store the private key as a GitHub Secret.
2. Store the SSH private key and the values your apps need as GitHub Secrets or Variables.
3. Describe each app's env in `vaults/` and the servers in `targets/`, see [Vaults And Targets](#vaults-and-targets).
4. Add a workflow that publishes the encrypted vaults to a GitHub Release with [`encrypt-env`](.github/actions/encrypt-env), see [`release.yml`](.github/workflows/release.yml).
5. Add a workflow that runs [`deploy`](.github/actions/deploy) for every target, see [`deploy.yml`](.github/workflows/deploy.yml).

## Vaults And Targets

A vault describes one encrypted env file. A target describes servers, the apps they run, and the vaults that feed each app. A target refers to vaults explicitly through `env_refs`; matching filenames mean nothing.

### Vaults

`vaults/mainframe-rybbit.yml`:

```yaml
asset: mainframe-rybbit.sops.env
keys:
  - mainframe
env:
  DOMAIN: ${MAINFRAME_DOMAIN}
  DISABLE_SIGNUP: true
```

- `asset` - name of the release asset to publish.
- `keys` - who can decrypt it: `mainframe` stands for `keys/mainframe.pub`.
- `env` - the exact variable names the app receives. `${NAME}` takes the value of that GitHub Secret or Variable; anything else is used as is.

### Targets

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
  beszel: {}
hosts:
  - deploy@app1.example.com
  - address: root@app2.example.com
    os: ubuntu
    reboot_at: "04:00 Europe/Berlin"
ssh_private_key_secret: DEPLOY_SSH_PRIVATE_KEY
sops_age_key_secret: MAINFRAME_AGE_PRIVATE_KEY
path: ~/flightdeck
keep_releases: 5
```

| Field | Meaning |
|-------|---------|
| `app_refs` | App catalogs to merge, as `owner/repo@tag`. This repository's catalog is not implicit. Two catalogs with the same app or file name fail the deploy. |
| `apps` | Apps to run, each with an optional `env_refs` list of encrypted assets, as `owner/repo@tag:asset`. Omit it for an app that needs no configuration. The same variable in two assets of one app fails the deploy; different apps can share names. |
| `hosts` | SSH addresses, or objects with `address`. `os` and `reboot_at` opt a host into [`upgrade`](.github/actions/upgrade/README.md#opting-in); `via` sets an SSH jump host. |
| `ssh_private_key_secret` | Name of the GitHub Secret with the SSH private key, not the key itself. |
| `sops_age_key_secret` | Name of the GitHub Secret with the private age key that decrypts this target's vaults. |
| `path` | Base directory on the host. Optional, default `~/flightdeck`. |
| `keep_releases` | Number of releases kept on the host. Optional, default 5. |

`@latest` means the latest GitHub Release of that repository. A target whose hosts are only upgraded omits `app_refs`, `apps`, and `sops_age_key_secret`; `deploy` and `renovate` skip it.

## Automated Deploy

The [`deploy`](.github/actions/deploy) action does all preparation on the runner:

1. Download the app catalogs and encrypted env files, and merge the catalogs into one release.
2. Check each app's env files for duplicate variables, decrypt them, write the app's `.env`, and render its `*.tpl` config files.
3. Push the release to each host over SSH and validate the declared data path owners.
4. Stop apps that are no longer in the target, and switch the `current` symlink to the new release.
5. For each app, pull images, correct data path owners, and run `docker compose up -d`.
6. Remove old releases, stopped containers, and unused images. The last two affect everything on the host, not only Flightdeck apps.

There is no automated rollback: fix the problem and deploy again.

On the host, the base directory looks like this:

```text
~/flightdeck/
├── current -> releases/20260101T120000Z
├── releases/          # One directory per deploy
└── apps-data/         # Data that survives deploys, one directory per app
```

## Core Applications

| Name | Purpose |
|------|---------|
| **traefik** | Reverse proxy and SSL certificates |
| **cloudflared** | Cloudflare Tunnel into Traefik |
| **homepage** | Dashboard with links to services |
| **gatus** | Status page and health checks |
| **beszel** | Server monitoring |
| **beszel-agent** | Agent for servers monitored by Beszel |
| **glitchtip** | Error tracking |
| **codecov** | Code coverage reports |
| **rybbit** | Web analytics |
| **databasus** | Database backups |
| **twofauth** | Two-factor authentication codes |

An app is served at `https://{app-name}.{DOMAIN}`. The variables it needs are the `${...}` references in its `docker-compose.yml` and `*.tpl` files, except `APP_NAME` and `DATA_DIR`, which the deploy sets itself.

The catalog is published with every release as `flightdeck-apps.zip`. Any other repository can publish its own `apps/` directory with [`build-apps-bundle`](.github/actions/build-apps-bundle) and be listed in `app_refs`.

### Networks

- **traefik** - connects Traefik with the apps it serves
- **internal** - private network of each app
- **databases** - connects database services, except Redis, with administration tools such as Databasus

## Adding a New Application

1. Create `apps/{app-name}/docker-compose.yml`:

   ```yaml
   include:
     - ../networks.yml
   x-vault-env: &vault-env
     MY_VAR: ${MY_VALUE}
   services:
     myapp:
       image: owner/myapp
       extends:
         file: ../common.yml
         service: main
       environment: *vault-env
       expose:
         - 8080
       labels:
         - "traefik.http.services.${APP_NAME}.loadbalancer.server.port=8080"
       volumes:
         - ${DATA_DIR}/data:/data
   ```

2. Add a health check that suits the image.
3. Create a vault with the variables the app needs, and add the app to a target.
4. Deploy to a real target, even a disposable one: apps cannot be run outside a deploy.

[AGENTS.md](AGENTS.md) describes the conventions for compose files, variables, config templates, and data owners.

## Troubleshooting

Connect to the host over SSH and use Docker Compose in the app's directory:

```bash
cd ~/flightdeck/current/apps/{app-name}
docker compose ps
docker compose logs -f
docker compose config    # prints secrets in plain text
```

- **App unreachable** - check that Traefik can reach it, from `~/flightdeck/current/apps/traefik`: `docker compose exec traefik wget -q --spider http://{service}:{port}`. Also check that the domain resolves to the host.
- **No SSL certificate** - check the Traefik logs and that its vault sets `DNS_CHALLENGE_PROVIDER` and that provider's credentials.
- **App cannot write its data** - see [data path owners](.github/actions/deploy/README.md#data-path-owners).

## GitHub Actions

Each action's README describes its inputs, outputs, and behaviour.

| Action | Purpose |
|--------|---------|
| [`load-vaults-matrix`](.github/actions/load-vaults-matrix) | Read `vaults/` into a workflow matrix |
| [`load-targets-matrix`](.github/actions/load-targets-matrix) | Read and validate `targets/` into a workflow matrix |
| [`encrypt-env`](.github/actions/encrypt-env) | Encrypt a vault and upload it to a release |
| [`build-apps-bundle`](.github/actions/build-apps-bundle) | Upload an `apps/` catalog to a release |
| [`build-bundle`](.github/actions/build-bundle) | Upload a zip archive of any paths to a release |
| [`deploy`](.github/actions/deploy) | Deploy a target |
| [`renovate`](.github/actions/renovate) | Pull new images behind the same tags and recreate containers |
| [`upgrade`](.github/actions/upgrade) | Upgrade the operating system of opted-in hosts |

Examples use `@main`; replace it with a release tag to pin a version. That tag is independent of the ones in a target's `app_refs`.

This repository's workflows run them as follows:

| Workflow | Runs |
|----------|------|
| [`release.yml`](.github/workflows/release.yml) | On every push to `main`: maintains the release pull request. When a release is created: publishes the catalog and encrypted vaults, then deploys every target. |
| [`deploy.yml`](.github/workflows/deploy.yml) | Manually, or from `release.yml`: deploys every target |
| [`renovate.yml`](.github/workflows/renovate.yml) | Daily at 03:00 UTC, or manually for selected apps |
| [`upgrade.yml`](.github/workflows/upgrade.yml) | Daily at 01:00 UTC, or manually |

### Building Missing Images

When upstream publishes releases but no container image, build one in a repository of your own. Name it `<software>-container`, in an organization, and add a `Dockerfile` with a `HEALTHCHECK` and this `.github/workflows/sync.yml`:

```yaml
name: Sync
on:
  schedule:
    - cron: "0 1 * * *"
  pull_request:
  workflow_dispatch:
    inputs:
      version:
        description: Upstream release to build again. Leave empty to build the missing ones.
        required: false
jobs:
  sync:
    permissions:
      contents: read
      packages: write
    uses: rubykatzen/flightdeck/.github/workflows/sync-container-shared.yml@main
    with:
      upstream: owner/software
      version: ${{ inputs.version }}
      telegram-chat-id: ${{ vars.TELEGRAM_CHAT_ID }}
    secrets:
      telegram-bot-token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
```

[`sync-container-shared.yml`](.github/workflows/sync-container-shared.yml) builds the upstream releases that have no image yet, with the upstream source as the build context and the release tag in the `VERSION` build argument. It waits for each image to become healthy, publishes it as `ghcr.io/<organization>/<software>` with the same tag, points `latest` at the upstream latest release, and sends a Telegram message. The first run builds only the latest release. Outside `main`, including pull requests, nothing is published. Schedule it before `renovate`, which then delivers the new image.

## Additional Resources

- [AGENTS.md](AGENTS.md) - architecture and conventions, for developers and AI agents
- [RETIRED.md](RETIRED.md) - apps removed from the catalog, and why
- [CHANGELOG.md](CHANGELOG.md) - release history

Similar projects, also useful as a source of Compose definitions: [Dokploy](https://dokploy.com), [Runtipi](https://runtipi.io), [Coolify](https://coolify.io), [Portainer](https://www.portainer.io).

## License

Flightdeck is released under the [MIT License](LICENSE).
