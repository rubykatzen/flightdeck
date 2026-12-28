# load-targets-matrix

Composite GitHub Action that reads every target manifest in a directory into a GitHub Actions matrix, validating each one's required shape. Sibling to [`load-vaults-matrix`](../load-vaults-matrix), same shape, for `vaults/*.yml` instead.

## Usage

```yaml
- uses: rubykatzen/flightdeck/.github/actions/load-targets-matrix@main
  id: load-targets
  with:
    # directory: targets  # optional, default shown
```

The action exposes `matrix`, containing `{ "include": [...] }`, and `count`. Each matrix item merges the manifest's own top-level YAML fields with `name` (the file's basename) and `manifest` (its path).

Every manifest must set `hosts` (non-empty list) and `ssh_private_key_secret` (non-empty string - the name of the GitHub Secret holding this target's SSH private key). A target that runs apps must also set `app_refs` (non-empty list), `apps` (non-empty object) and `sops_age_key_secret` (non-empty string - the name of the GitHub Secret holding this target's private SOPS age key); a target that only exists for [`upgrade`](../upgrade) omits all three, and every one of its hosts must then set `os`. Each `hosts` entry must be a non-empty `user@host` string or an object with a non-empty `address`; an object may also set `via` (a non-empty `user@host` jump host) and `os` (`ubuntu` or `routeros`), which then requires `reboot_at` as a quoted `HH:MM` or `HH:MM Area/City` string, the zone being a known IANA name, and any other field is rejected. `routeros` hosts are only allowed in a target without apps. This fails the matrix build immediately, with an error naming the specific broken target, rather than letting a malformed manifest reach the [`deploy`](../deploy)/[`renovate`](../renovate)/[`upgrade`](../upgrade) actions much later, after a checkout and dependency install on a different job entirely.

Files may use either the `.yml` or `.yaml` extension. Filenames must match `^[a-z0-9][a-z0-9-]*$` and be unique per directory; duplicate top-level YAML keys within a manifest are rejected.
