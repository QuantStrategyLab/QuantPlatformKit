"""Description of the generated pin pull requests, in the headings of the PR template."""


def downstream_pr_body(qpk_sha: str) -> str:
    return f"""## AI assistance

None: written by the scheduled pin workflow of QuantPlatformKit.

## What changed

Aligns the QuantPlatformKit pin with `{qpk_sha[:12]}` and refreshes `uv.lock` where the repository uses one.

## How verified

The workflow resolved the pins before opening this pull request. The checks of this repository run on it.

## Why

Keeps this repository on the staged QuantPlatformKit revision.

## Risk

Dependency pins only. Revert this pull request to return to the previous revision.
"""
