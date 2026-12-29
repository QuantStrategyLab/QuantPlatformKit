# Contributing

Thanks for contributing to `QuantPlatformKit`.

Documentation follows the [QuantStrategyLab documentation style guide](https://github.com/QuantStrategyLab/.github/blob/main/docs/STYLE_GUIDE.md).

## Ground Rules

- Prefer small, low-risk pull requests.
- Keep refactors separate from behavior changes.
- Add or update tests when changing runtime behavior.
- Do not use deployment or scheduled workflows as a substitute for local verification.
- Changes touching live trading, credentials, permissions, Cloud Run, or exchange/broker APIs must be verified in a test environment or dry run before merging; do not edit production based on examples alone.

## Branching and Pull Requests

- Create a topic branch for each change.
- Open a pull request with a short summary and a concrete test plan.
- Wait for CI to pass before merging.

## Local Verification

Use the [development installation](README.md#quick-start) and run the local checks before opening a pull request.

```bash
ruff check .
LIFECYCLE_SOURCE_REVISION="$(git rev-parse HEAD)" PYTHONPATH=src python -m pytest -q tests
```
