# renovate

Composite GitHub Action that re-pulls and recreates one-or-more apps' containers on a target already present in the caller's own checkout, without touching versions - no new app bundle, no new vault-sourced env, no rebuilt release tree. Just `docker compose pull && docker compose up -d` per requested app, against its already-current release, on each of the target's hosts. Sibling to [`deploy`](../deploy), same shape, deliberately narrower job.

## Usage

```yaml
jobs:
  renovate:
    strategy:
      matrix: ${{ fromJson(needs.load-targets.outputs.matrix) }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: rubykatzen/flightdeck/.github/actions/renovate@main
        id: renovate
        with:
          apps: ${{ inputs.apps || '[]' }}                                 # optional, JSON array e.g. '["traefik","rybbit"]'; '[]' means every app
          target-manifest: ${{ matrix.manifest }}                          # required, path in this repository
          ssh-private-key: ${{ secrets[matrix.ssh_private_key_secret] }}
          # github-token: ${{ secrets.GITHUB_TOKEN }}                       # optional, default: unset (skip ghcr.io login)
          # tailscale-oauth-client-id: ${{ vars.TAILSCALE_OAUTH_CLIENT_ID }}  # optional, default: unset (skip joining a tailnet)
          # tailscale-oauth-secret: ${{ secrets.TAILSCALE_OAUTH_SECRET }}    # required only if tailscale-oauth-client-id is set
      - name: Notify Telegram
        if: steps.renovate.outputs.updated == 'true'
        uses: rubykatzen/baseline/.github/actions/send-telegram-message@v0.19.1
        with:
          message: ${{ steps.renovate.outputs.telegram-message }}
          telegram-bot-token: ${{ secrets.TELEGRAM_BOT_TOKEN }}
          telegram-chat-id: ${{ vars.TELEGRAM_CHAT_ID }}
          parse-mode: MarkdownV2
```

Not every target runs every requested app - `renovate.py` decides that itself, from the target manifest's own `apps` mapping, and simply does nothing (never opening an SSH connection) if none of the requested apps are present. An empty `apps` array means every app the target runs, which is what a scheduled run passes. A misspelled app name matches nothing anywhere, and the run still succeeds. To tell whether a host's image actually changed (rather than the pull being a no-op), it compares the immutable image IDs used by each Compose service before the pull and after `docker compose up`, and exposes that as this action's own `updated`/`updated-hosts`/`updated-items`/`target-name` outputs. `updated-items` is the structured JSON form used to group changed services by app and host and show their version transitions in notifications; it uses the image's OCI version label when available and falls back to a short image ID. `updated-hosts` remains available as the original comma-separated compatibility output.

After every requested app has been pulled and recreated on a host, that host gets a `docker container prune -f && docker image prune -a -f` pass - the same cleanup `deploy.py` already runs after every deploy. It runs once per host per invocation regardless of whether any app's image actually changed, since a previous renovate run's now-superseded image is what's being cleaned up, not the one just pulled. Without it, repeated renovate runs across several apps leave the old image behind every time, and those dangling layers silently accumulate until the disk fills - see [#219](https://github.com/rubykatzen/flightdeck/issues/219) for the production incident that prompted this. `docker image prune` only ever removes images with no container referencing them, so an image still backing a running container is never touched.

The action prepares a host-grouped message as `telegram-message` only when something changed, but never sends it or receives Telegram credentials. Sending the message is the *caller's* job, as a separate step reading that output, same as shown above - a different caller is free to wire up a different channel, or none, without forking this action.

Same checkout model as [`deploy`](../deploy): this action never checks out anything itself, it just reads `target-manifest` from whatever the caller's own preceding `actions/checkout` step already put on disk.

`github-token` is optional, unlike in `deploy` - this action never resolves/downloads anything, so the only use for it is forwarding `GITHUB_TOKEN` to each host for a `docker login ghcr.io` before `docker compose pull`, letting a private GHCR image get re-pulled. Leave it unset if every renovated app's image is public. That login is scoped to a throwaway `DOCKER_CONFIG` directory, removed once the pull finishes, rather than the host's default `~/.docker/config.json` - see [`deploy`](../deploy) for the reason.
