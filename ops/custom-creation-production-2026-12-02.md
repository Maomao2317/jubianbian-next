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

## Verified production deployment

Initial application revision: `e6423ef2c541f1c3b49cd468ae1ae465b2c43577`.
Helper-only follow-up: `78e72e0fd94049a6b0ccc0d57613dbef479379e6`
streams the existing 3,890.8 MiB database verification without loading it all
into memory. Actual candidate image: 32 backend tests passed, no network.
Three-account DeepSeek smoke passed with generation, correction, 60 synthetic
points charged, failure refunded, TXT/MD/DOCX exports and v3.3 prompt verified.
The existing production database tables had identical before/after digests.
The private staging canary ran the exact image subsequently used in production.

Final application revision: `1af8f572ad3c8d0cb96b152742a028b304e4a354`.
Final build: `custom-creation-production-20261202-1af8f57`.
The final follow-up changes only creation.js and app.css in the image: the
creation sidebar adaptation entry now opens the existing coming-soon modal,
and the workspace sidebar prevents shrinking/clipping promotional cards,
keeps a 24px gap and scrolls when a short viewport cannot fit all content.
The first UI switch deferred while a newly submitted creation job was active;
the subsequent idle switch completed at about 16:46 Asia/Shanghai.

Final public health verified at 16:51 Asia/Shanghai: status ok, production,
matching final build. Public changed asset hashes match the pushed revision.
Browser verification confirmed the creation project list loads, both workspace
and creation-page adaptation entry behavior, and the 24px sidebar card gap.
Every existing video backend file and its settings remain unchanged. No cast
identity/batch identity code or adaptation implementation was added. Normal
staging fingerprint remained unchanged through both switches.

Private server evidence:

- `/opt/jubianbian-custom-creation-production-20261202-e6423ef/`: prepared,
  deployment and public verification JSON, regression log and `backup/before.sqlite3`.
- `/opt/jubianbian-custom-creation-production-20261202-1af8f57/`: final deployment
  and public verification JSON, prior JS/CSS and the pinned image reference.
- `/opt/jbb-creation-promote-runner-e6423ef/`: preparation, deployment and UI
  patch logs. These private receipts contain no credentials in Git.
