# build-bundle

Composite GitHub Action that builds a zip archive from the given paths and uploads it to an existing GitHub Release. It fails if the archive would contain runtime state or env files (`.env`, `apps.env`, `apps-data/`, `backups/`); `apps/*/.env` files are left out instead.

To publish an `apps/` catalog, use [`build-apps-bundle`](../build-apps-bundle), which sets the defaults for it.

## Usage

```yaml
- uses: actions/checkout@v7
- uses: rubykatzen/flightdeck/.github/actions/build-bundle@main
  with:
    paths: apps                                     # required, one path per line
    bundle-name: flightdeck-apps.zip                # required
    release-tag: ${{ needs.release.outputs.tag }}   # required, must already exist
    token: ${{ secrets.GITHUB_TOKEN }}              # required
```

The calling job requires `contents: write` permission. An asset with the same name is replaced. The `bundle-path` output holds the path of the archive on the runner.
