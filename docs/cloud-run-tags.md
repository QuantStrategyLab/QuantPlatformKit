# Cloud Run revision tags

[The tag allocator](../src/quant_platform_kit/operators/cloud_run_tags.py)
works offline. `headroom(service_name)` subtracts the original name length
from a budget of 46 characters. `allocate_tag` tries the preferred tag if it
fits. Otherwise it derives one shorter tag. No room yields `TAG_IMPOSSIBLE`.
Stop on a `Refusal`. Never overwrite an occupied tag.

## Ownership and inventory

Supply the full, fresh tag inventory including zero-traffic revisions.
An unknown revision is occupied. A revision match alone cannot establish
ownership. Keep a single private job-local journal across processes and
restarts. Let the allocator create the journal in a private directory. A
missing journal after restart, corrupt state or an uncertain write requires
reconciliation. Never replace the journal to force a reservation.

## Traffic and restore

`lifecycle_for_impossible_tag` defaults to `STOP`. A 99/1 warmup plan
requires an exact `WarmupApproval` for the target and operation, an impossible
tag, `no_traffic=False` and `image_only=False`. The caller must authenticate
the approval. The plan confers no permission to change traffic.

The caller owns the exclusive claim, fresh readback and any authorized
restore. Preserve the previous traffic distribution and tags. If a change
fails, verify restoration before cleanup. On a lost claim or uncertain
result, stop and reconcile. Keep operational identifiers private.
