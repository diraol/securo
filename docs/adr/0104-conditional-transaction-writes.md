# 0104. A conditional edit protects the transaction detail the caller reviewed

- Status: Proposed
- Origin: #2644

## Context

An editor can save a transaction after a second editor has changed the amount, replaced category lines or linked a transfer. A timestamp on the parent alone misses child-only changes. A check before the write lock leaves a race.

## Decision

The detail endpoint returns a strong ETag for the serialized detail, the viewer currency and the workspace restore generation. The edit and delete services compare an optional If-Match after locking and reloading the target. A mismatch returns 412 before mutations or attachment cleanup. A matching precondition that would also mutate another transaction returns 409. Clients without the header retain their existing behavior. A wildcard checks only existence.

The workspace generation is held with a shared row lock for reads and writes. A transaction-replacing restore takes a conflicting lock and advances the generation in the restore transaction. Restoring an old copy must not revive an old validator, even when the returned JSON is identical. A configuration-only restore keeps the generation.

Lock related transactions in ID order and serialize split and category-line replacement on the parent. Automatic matching must avoid waiting in the opposite order when the editor already holds the original.

## Consequences

Visible display changes can invalidate an edit. Clients should preserve unsaved input, show a fresh detail and require review before retrying. Never remove If-Match to force a retry. This contract does not provide multi-row conditional writes or validate bulk operations. The migration adds one generation per workspace. Downgrading loses that history.
