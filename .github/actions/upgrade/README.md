# upgrade

Composite GitHub Action that upgrades the operating system of each opted-in host of a target already present in the caller's own checkout and, when a host needs a reboot afterwards, schedules it for that host's `reboot_at` time. Sibling to [`deploy`](../deploy) and [`renovate`](../renovate), same checkout-free shape, but it never touches apps, releases, or vaults.

## Usage

```yaml
jobs:
  upgrade:
    strategy:
      fail-fast: false
      matrix: ${{ fromJson(needs.load-targets.outputs.matrix) }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: rubykatzen/flightdeck/.github/actions/upgrade@main
        id: upgrade
        with:
          target-manifest: ${{ matrix.manifest }}                          # required, path in this repository
          ssh-private-key: ${{ secrets[matrix.ssh_private_key_secret] }}
          # tailscale-oauth-client-id: ${{ vars.TAILSCALE_OAUTH_CLIENT_ID }}  # optional, default: unset (skip joining a tailnet)
          # tailscale-oauth-secret: ${{ secrets.TAILSCALE_OAUTH_SECRET }}    # required only if tailscale-oauth-client-id is set
      - name: Notify Telegram
        if: ${{ !cancelled() && steps.upgrade.outputs.telegram-message != '' }}
        uses: rubykatzen/baseline/.github/actions/send-telegram-message@v0.19.1
        with:
          message: ${{ steps.upgrade.outputs.telegram-message }}
          telegram-bot-token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          telegram-chat-id: ${{ vars.TELEGRAM_CHAT_ID }}
          parse-mode: MarkdownV2
```

## Opting In

Upgrading is opt-in per host. A host opts in by being an object with `os` and `reboot_at` in the target manifest's `hosts` list:

```yaml
hosts:
  - address: root@app1.example.com
    os: ubuntu
    reboot_at: "03:30"
  - address: root@app2.example.com
    os: ubuntu
    reboot_at: "05:00 Europe/Berlin"
  - deploy@app3.example.com
```

A plain `user@host` string, or an object without `os`, is skipped. `os` is `ubuntu` or `routeros`. `reboot_at` must be quoted: YAML reads an unquoted `14:30` as the base-60 number 870. It takes two forms:

- `HH:MM` is the host's own clock, so its meaning depends on the host's time zone, and a host on UTC reboots an hour earlier or later in local terms when daylight saving time changes.
- `HH:MM Area/City` is that time in the given IANA time zone, whatever zone the host itself is in, and follows that zone's daylight saving time. `load-targets-matrix` rejects an unknown zone. Fixed offsets such as `+01:00` are not accepted, since they would not follow daylight saving time.

With a zone, the action computes the next occurrence in that zone. A time that a daylight saving change skips moves forward by the gap (`02:30` becomes `03:30` that night), and a repeated one takes its first occurrence. The reported reboot time is shown in the given zone.

- On Ubuntu the moment is scheduled as an absolute timestamp with `systemctl reboot --when=@<epoch>`, so it stays exact even while the host's own clock changes for daylight saving time. This needs systemd 254 or later (Ubuntu 24.04 and newer); on an older host, use plain `HH:MM`.
- On RouterOS the one-shot scheduler entry takes the router's own date and time, so the moment is converted into the router's `time-zone-name`, or its fixed `gmt-offset` when that is `manual`, date included when the conversion crosses midnight. When that moment falls in the hour the router's clock shows twice as daylight saving time ends, the scheduler cannot tell the two apart: the host fails for that run with an explicit error, and any existing entry is left untouched.

`via` is an optional SSH jump host (`user@host`) for a device the runner cannot reach directly, for example a router on a LAN behind a server that is on the tailnet. The same key is used for both hops. `deploy` and `renovate` accept both host forms too, honour `via`, and otherwise only use `address`.

A target that only exists to be upgraded, such as a set of routers, may omit `app_refs`, `apps` and `sops_age_key_secret` altogether; every one of its hosts must then set `os`. `deploy` and `renovate` skip such a target without connecting to it. RouterOS hosts are only allowed in such a target.

```yaml
hosts:
  - address: admin@192.168.88.1
    os: routeros
    reboot_at: "04:00"
    via: root@100.75.53.13
ssh_private_key_secret: ROUTERS_SSH_PRIVATE_KEY
```

On Ubuntu the action needs to connect as `root`, since it runs apt, `systemd-run` and `shutdown`. It checks that `/etc/os-release` matches the manifest's `os` before changing anything. On RouterOS it needs a user in the `full` group, with the key imported for that user, and checks that `/system resource get platform` reports `MikroTik`.

## Behaviour On Ubuntu

1. Cancel a reboot still pending from an earlier run (`shutdown -c`), so a run that starts late cannot be interrupted by it in the middle of `dpkg`. Then run `apt-get update` and `apt-get full-upgrade`, without prompts, for every configured apt repository. A configuration file the administrator changed keeps the installed version (`--force-confold`); one they never touched takes the maintainer's version (`--force-confdef`). `needrestart` restarts affected services automatically.
2. If `/var/run/reboot-required` exists, schedule a reboot with `shutdown -r <reboot_at>`, which is the next time the host's own clock reaches `reboot_at`, or with `systemctl reboot --when=@<epoch>` when it names a zone. A reboot still pending from an earlier run is scheduled and reported again, also when this run's apt failed.
3. Report the packages that were upgraded, installed or removed, and the scheduled reboot time, as `updated-items` and a prepared `telegram-message`. `updated-items` lists every package with its versions; the message only counts them per host (`159 packages upgraded, 5 installed`), since an apt run can change hundreds and the full list is in the job log. A host where nothing changed and no reboot is pending is left out; when that is every host, `updated` is `'false'` and no message is prepared unless a host failed.

Installing and rebooting are deliberately separate. GitHub does not guarantee when a scheduled workflow starts, so packages are installed whenever the run happens, and the host's own clock takes care of the reboot.

Policy is rolling release: no backups, held packages or per-package exceptions. Breakage is found by monitoring and fixed afterwards.

## Behaviour On RouterOS

1. Run `/system package update check-for-updates once` against the update channel already configured on the router; the action never changes the channel.
2. If the latest version differs from the installed one, run `/system package update download` and wait until the status reports the download is complete. Nothing is installed yet.
3. Schedule the reboot that installs it: a one-shot `/system scheduler` entry named `flightdeck-upgrade` that removes itself and runs `/system reboot` at the next `reboot_at`, written in the router's own date and time. Removing itself first keeps the entry from firing a second time when the router boots with its clock behind. Any earlier `flightdeck-upgrade` entry is replaced, and removed when the router is already up to date.
4. Once RouterOS is current, compare the RouterBOOT firmware (`/system routerboard`, the bootloader on the board itself). New firmware ships inside the RouterOS package but is only written by `/system routerboard upgrade` and applied by a further reboot. When `current-firmware` lags behind `upgrade-firmware`, the scheduler entry for the next `reboot_at` runs `/system routerboard upgrade; :delay 10s; /system reboot` after removing itself instead, so the firmware is written right before the reboot. A device without RouterBOARD firmware, such as a CHR virtual machine, skips this step.
5. Report the version change (`routeros`, or `routerboot` for the firmware) and the reboot time. Unlike on Ubuntu, the message shows the version change itself. Anything downloaded or scheduled by an earlier run but not yet applied is scheduled and reported again.

A new RouterOS version therefore takes two nights: RouterOS is installed by the first reboot and the firmware by the second, each at `reboot_at`, so a router never reboots more than once a night or outside its window. The firmware upgrade runs from the scheduler rather than the SSH session because interactively it asks for confirmation; `auto-upgrade` in `/system routerboard settings` is left as configured. The router reports a failed check or download as a status starting with `ERROR`, which fails that host, as does an empty latest version; neither touches an existing scheduler entry. RouterOS exits 0 over SSH even when a command fails, so the scheduler entry is read back and the host fails unless it matches and its policy includes `reboot`.

## Surviving A Dropped Connection

This applies to Ubuntu. An upgrade can restart Tailscale, which carries the SSH connection, or OpenSSH itself. The apt run is therefore started as a transient systemd unit (`systemd-run`), outside the SSH session, writing its output and exit status to `/var/lib/flightdeck-upgrade/`. The action then polls for that status over a fresh connection every 15 seconds, reconnecting as needed, for up to 90 minutes. Both apt commands wait up to 30 minutes for the dpkg lock, which `unattended-upgrades` may hold, instead of failing on it.

The files of a successful run are removed afterwards. After a failed run the log stays at `/var/lib/flightdeck-upgrade/flightdeck-upgrade-<timestamp>.log`, and its last lines are printed in the job log.

## Failures

Every opted-in host is attempted, whatever went wrong on an earlier one. The action then fails if any host was unreachable, was not running the expected OS, answered unexpectedly, or its upgrade failed or timed out, so the run shows up as failed. Their addresses are listed in `failed-hosts`, and the prepared `telegram-message` then says `failed` and lists them first, so a message is prepared even when every host failed. Outputs for the hosts that succeeded are still written, so a caller using `!cancelled()` as above still sends the notification. Details stay in the job log, not in the message.
