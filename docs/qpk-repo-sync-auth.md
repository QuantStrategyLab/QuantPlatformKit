# Dependency pin automation

`update-qpk-pin.yml` and `advance-staged-qpk-pin.yml` manage the candidate
revision. `open-downstream-qpk-pin-prs.yml` prepares compatible downstream
pin changes. A candidate does not update deployed services.

## Rotation and failover

The workflows use short-lived GitHub App installation tokens. The App ID
is configured through `QSL_GITHUB_APP_ID`. The primary mint uses
`QSL_GITHUB_APP_PRIVATE_KEY`. The health check uses `continue-on-error` on
that step so it can try `QSL_GITHUB_APP_PRIVATE_KEY_SECONDARY` if minting
fails. Use one key per mint, never concatenating keys.

The read-only `qpk-github-app-health` workflow checks repository access and
`QPK_PIN` readback. A token without the required permissions fails the
access check. Changing keys cannot grant additional permissions.

The downstream workflow passes the selected installation token to scripts
as `QSL_REPO_SYNC_TOKEN`. This is a step environment variable.

Broker or trading secrets are completely separate from pin automation.
Never store keys or tokens in the repository or print them in logs.
