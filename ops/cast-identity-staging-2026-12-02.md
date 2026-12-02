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

## Complete-batch correction candidate, 2026-12-02

The ten-episode audit showed scene-local label collisions and contaminated
profile evidence despite prompt-only improvements. The new candidate assigns
server-owned scene/actor references and asks the existing Doubao model to align
the complete batch after all episodes finish. Identity plans must cover every
actor exactly once, cite current-scene or same-episode source evidence, preserve
confirmed names and keep distinct same-scene actors separate. Relative captions
such as “某某父亲” do not prove the current actor is named 某某.

Plans can update generated identity labels, speakers and specific actor mentions
in action text. Dialogue, subtitles, other block text, timestamps and scene/block
order are preserved. Uncertain or invalid plans retain a downloadable draft with
explicit P0 review findings. Original snapshots, plans, references, warnings and
provider usage are persisted. A database lease prevents duplicate calls; source
fingerprints prevent stale publication after concurrent edits or retries.
The worker continues claiming new jobs while background finalization waits.

The first real evidence replay returned duplicate/missing actor references and
cross-scene proof references. Validation rejected it without modifying tasks.
The provider now permits one bounded reference repair with exact error feedback
and verified name anchors; both calls' usage is retained. A name occurring only
in somebody else's relative caption is rejected as a canonical name.
The second replay exposed a disputed child-name group. Such groups are now
quarantined as separate original labels with explicit findings; confirmed groups
can still align. Role labels (新娘/寡妇/司仪/宾客) are excluded from personal names.

Code review covered immutable source text, scene-local substitutions, delivery
metadata preservation, DB lock boundaries, stale publication, lease ownership,
cost accounting and staging-only release scope. Local validation: 245 backend
checks plus five release guard checks passed. This is engineering verification;
real ten-episode evidence replay is still required to assess model accuracy.

The release overlays only providers, script, task_store, worker and the two new
batch_identity modules on the pinned current staging image. Current baseline:
`cast-identity-20261202-622f0d1`. Production has no deployment target. The unrelated
local adaptation.py edit and private screenplay/evidence data are excluded.

## Verified-name projection fix, 2026-12-02

The fresh ten-episode run completed, but its stored alignment plan was rejected
with `已证实姓名不能退回泛称`. Inspection showed the heroine's complete group
already used her confirmed full name; a different group treated the relative
address `他叔` as a verified personal name, and a child's nickname disagreed with
the model-selected display name. That veto prevented every group's publication.

`batch-cast-v3` excludes relative addresses from personal-name anchors. Within an
already evidenced group, the server selects its verified existing name anchor;
source-attested shortened names use the longest compatible confirmed name.
Different confirmed names (including homophones) stay isolated for review.
Fabricated anchors, missing/duplicate refs, invalid local proof and same-scene
merges remain rejected. Dialogue and captions remain immutable. Normalization
preserves both v2 and v3 identity metadata. No drama-specific mapping is used.

Reviewed scope: two application modules, targeted regressions and the staging
release baseline. Local checks: 255 passed across the release suite and guards.
Deploy only to staging from pushed source. Do not rewrite existing task results,
regenerate videos or call the model for this release. A read-only saved-plan
replay may verify the implementation without publishing a corrected manuscript.

First deployment: `8020f023aef81e1e262bacdb44433922abbeb235`, build
`batch-identity-20261202-8020f02`; 250 server backend checks passed, runtime
hashes/health verified, production fingerprint unchanged. Saved-plan replay
then exposed a separate model group combining an unresolved animal reference
with a child. The validator formerly stopped the entire batch on that group.
The follow-up isolates such a disputed group and removes revisions targeting
it, retaining all original member labels with review findings. The remaining
confirmed groups can publish. A targeted regression also checks that quarantined
speaker targets cannot leak through. Local identity/release guards: 28 passed.
Existing tasks are not rewritten and no paid model call is made.

The follow-up `c6e2dbe296fc1d8c6cf4312f8eb692cb1b5e538c` passed 251
server checks and deployed with verified health/hashes and unchanged production.
Replay then found a child group whose chosen display name did not match its
anchor label. This is rejected as an invented name; now only that group is
quarantined, retaining original labels. Confirmed groups still proceed. Missing,
duplicate and same-scene member references remain atomic validation errors.
