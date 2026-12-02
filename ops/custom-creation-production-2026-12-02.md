# Custom creation production promotion

Base: production Ark transport revision `aa7d073`, pinned live production image.
Only custom creation and its workspace UI are promoted from staging revision
`7ef9c8b` (the same creation implementation remains present in staging `9d824b8`).
Creation uses the unchanged v3.3 prompt, source validation, correction, 20-point
generation/refunds, imports, edits, per-episode regeneration and exports.

The creation contracts and settlement helper are isolated from adaptation.
DeepSeek non-stored SSE support lives in a creation-only module and shares the
existing provider admission controls. The production `providers.py`, `script.py`,
`processing.py`, `worker.py`, task storage and every other existing backend
implementation remain byte-identical. Config adds only the creation model id;
main adds only creation initialization/routes. No adaptation implementation or
batch identity module is included. Adaptation continues opening the existing
coming-soon dialog. Existing video/admin UI behavior is retained.

Reviewed imports, provider isolation, shared admission, non-replay of accepted
requests, accounting, exports, frontend routing and release allowlist. Local
targeted backend checks: 28 passed; four creation transport checks passed.
Seven existing frontend checks pass after updating the workspace expectations
for the requested new creation card. Python/JavaScript syntax and route
isolation are checked. The release repeats regressions in the actual candidate
image without network, then deploys that image to a private staging canary for
health/API/assets and three-account synthetic model verification. The normal
staging service is protected by its container fingerprint.

Production switch requires no queued/running/uploading/finalizing work under
the database writer lock. It saves the existing source and SQLite backup,
checks unchanged effective settings/mounts/ports, compares complete application
file manifests and old database table content, and verifies served assets and
creation authentication. Failure rolls back to the exact previous image.
Deployment receipts are written to the private server release directory.
