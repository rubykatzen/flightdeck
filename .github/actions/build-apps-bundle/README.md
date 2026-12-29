# build-apps-bundle

Composite GitHub Action that publishes an `apps/` catalog as a GitHub Release asset, so that targets can list the repository in `app_refs`. A thin wrapper around [`build-bundle`](../build-bundle) with defaults for `paths` and `bundle-name`.

## Usage

```yaml
- uses: actions/checkout@v7
- uses: rubykatzen/flightdeck/.github/actions/build-apps-bundle@main
  with:
    release-tag: ${{ needs.release.outputs.tag }}   # required, must already exist
    token: ${{ secrets.GITHUB_TOKEN }}              # required
    # paths: apps                                   # optional, default shown
    # bundle-name: flightdeck-apps.zip              # optional, default shown
```

The calling job requires `contents: write` permission. The archive must contain an `apps/` directory.

`flightdeck-apps.zip` is the asset an `app_refs` entry such as `owner/repo@latest` resolves to. With another `bundle-name`, the entry has to name it: `owner/repo@latest:other-name.zip`.
