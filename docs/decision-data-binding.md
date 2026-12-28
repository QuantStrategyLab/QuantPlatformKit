# Decision data and execution quotes

[DecisionDataBinding](../src/quant_platform_kit/data/decision_data_binding.py)
identifies the historical data behind a decision. `DecisionDataArtifactPort`
provides that history. Use `ExecutionQuotePort` for short-lived prices at
order entry. The broker supplies positions and account facts independently.

The binding distinguishes `legacy_runtime_fetch`, `artifact_optional` and
`artifact_required`. A legacy observation cannot establish verified artifact
coverage. A required artifact must match its binding and be verified.

[The price series reader](../src/quant_platform_kit/data/decision_price_series_artifact.py)
checks a canonical research input manifest and the member bytes of
`decision-price-series.json`. It checks scope, final trading date, adjustment
convention and source. A mismatch invalidates the historical series.
Keep locations, credentials, signed URLs and raw data out of public reports.
