# QuantPlatformKit

QuantPlatformKit is the shared Python library for one software-managed portfolio.
Strategies supply decisions. Broker services use this library to check them,
record execution state, reconcile orders and report account facts.

## Status

Cloud schedulers trigger services. Operators see state in the web console
and Telegram. Older broker services still report daily balances and positions
for the digest. Their strategy schedules are paused.

## What this is

- **Core** uses frozen monthly fund allocation rules called V2 in the code.
- **Intraday** takes long or short Nasdaq 100 exposure through leveraged ETFs.
  It has a fixed small share and closes positions each evening.
- **Trend** holds one trend-following fund at a fixed small share.

Each part can be off, in shadow (records only), in paper (a broker practice
account) or live. A deterministic gate decides whether an action may proceed.
AI reviews are advisory.

## What this is not

The library is not a trading service. Never turn research results, plugin
output, a review or a schedule into trading permission. Keep stop, pause,
loss, identity and reconciliation checks in the execution path. Never retry
an uncertain submission without reconciling it.

## Quick start

Use Python 3.11 for development. Package metadata declares Python 3.10 or later.
From the repository root, in a virtual environment, run

```bash
python -m pip install -e ".[dev]"
ruff check .
PYTHONPATH=src python scripts/check_common_facade_imports.py
LIFECYCLE_SOURCE_REVISION="$(git rev-parse HEAD)" PYTHONPATH=src python -m pytest -q tests
```

The monitor tests need a source revision. CI supplies `GITHUB_SHA`. The
local command uses the checked-out commit. The wheel test installs the
research dependencies in a separate environment.

The library runs inside its consumers. To check the packaged core policy
locally without a service, broker connection or credentials, run

```bash
python - <<'PY'
from quant_platform_kit.risk import load_v2_policy

spec = load_v2_policy()
spec.require_frozen()
spec.require_clock_stopped()
print(spec.status, spec.bucket_b_symbol)
PY
```

Use `quant-strategy-spec --help` for local specification validation and
`quant-lifecycle --help` for lifecycle commands. Some lifecycle commands
write records or send alerts. Check their scope before running them.

## Configuration

Consumers pin a Git revision. `QPK_PIN` identifies a candidate for downstream
updates. Each consumer selects its installed revision through its own pins.
Test imports and behavior before advancing them.

Keep account bindings, storage locations and credentials in protected
configuration. Never put them in examples, logs or test fixtures.

## Architecture

See the [architecture](docs/ARCHITECTURE.md) and [contract index](docs/README.md).

## Repository layout

- [Python package](src/quant_platform_kit/) contains shared contracts and adapters.
- [Schemas](schemas/) and [packaged schemas](src/quant_platform_kit/schemas/) define interchange formats.
- [Scripts](scripts/) support validation and dependency pins.
- [Tests](tests/) cover contracts and integrations.

## Contributing

Read [Contributing](CONTRIBUTING.md) and the [repository rules](AGENTS.md).

## Security

Use the [security policy](SECURITY.md) for private disclosure.

## License

[MIT](LICENSE)
