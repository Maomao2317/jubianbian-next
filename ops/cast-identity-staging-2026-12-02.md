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

Verified deployment on 2026-12-02 at 11:13:18 Asia/Shanghai (03:13:18 UTC):

- Pushed application revision: `622f0d1637245d7ec0c73c533901603a86d196a5`.
- Staging build: `cast-identity-20261202-622f0d1`.
- Image: `sha256:b375dae6a77c44b3dc746f02f62dbbc610c25a9e97851b6cf3a7bda07cf18b8c`.
- Model preserved: provider `ark`, `doubao-seed-2-1-turbo-260628`.
- Server isolated regressions: 193 tests passed, network disabled; local release
  guard checks: 4 passed. Final compact-context assertions: 45 provider tests passed.
- Recognition queue had no active compute/local uploads; adaptation and custom
  creation guards also passed under the writer lock before stopping staging.
- Health returned `status=ok`, `environment=staging` and the matching build.
- Runtime source hash matched the pushed revision. Effective settings except the
  build, mounts and port bindings were verified unchanged. Deployment hold retained.
- Production container ID, image and StartedAt matched before preparation and
  after deployment: `fa7551914259d2a51fb2c5b0cd858ed65337bd0305013c99f1d61905f930bae7`,
  `sha256:6db75655a0a2d77a7b9f4e8967f4372789aa76e08cebea56d3c0f9b4c3397614`,
  `2026-11-26T01:27:37.039670061Z`.

Server receipts: `/opt/jubianbian-cast-identity-20261202-622f0d1/prepared.json`
and `deployment.json` in the same directory; isolated output in `backend-tests.log`.
Runner output: `/opt/jubianbian-cast-runner-622f0d1/prepare.log` and `deploy.log`.
This documentation follow-up does not alter the deployed application revision.
No real-video or paid-model rerun was performed; offline regressions do not
establish real-video model accuracy. The unrelated local adaptation edit was
excluded from the commit and release image. Production was not deployed.
