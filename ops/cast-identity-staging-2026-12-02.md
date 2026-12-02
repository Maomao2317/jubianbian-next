# Doubao cast identity — staging only

Reviewed policy: confirmed names take priority; a distinguishable unnamed person
uses a stable short visual label; only unattributable sources use unknown speaker.
Clothing alone never establishes identity. Later direct name evidence promotes
the label and backfills structured identity fields while preserving dialogue.
The normal, compact retry and both review prompts share this policy. Compact
prior-cast context retains bounded appearance, clothing and identity evidence.
No drama-specific identities are embedded in application code.

Source baseline and staging build: `db5751967c18e3406db77ec4fe230ec682818221`.
Release branch: `codex/cast-identity-20261202`.
Only `backend/app/providers.py` is overlaid on the pinned current staging image.
The Doubao provider/model, data mounts, ports and all non-build settings remain.
Production has no deployment target in this helper.

Local validation: 193 backend regression tests passed, including later-evidence
backfilling, unchanged dialogue, stable labels and distinct people sharing clothing.
Release guard tests check staging-only scope, active jobs and exact rollback.
The server helper repeats the backend suite in a disposable container
with network disabled, checks source hashes and records production fingerprints.
Recognition, adaptation and creation jobs must be idle at the switch. Rollback
pins the exact prior image and settings. The staging automatic deployment hold
remains in place.

Deployment receipts (containing commit, image, hashes, health and fingerprints)
are written to `/opt/jubianbian-cast-identity-20261202-<sha7>/prepared.json` and
`deployment.json`. This document will be updated with the verified release SHA
after deployment. Offline regressions do not establish real-video model accuracy.
