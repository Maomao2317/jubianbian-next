# Sequential custom creation: staging verification

Application revision: `6efe69e`, pushed to
`codex/episode-title-staging-20261203` before deployment.
Staging baseline: `9d824b8`, build `batch-identity-20261202-9d824b8`.
Verified staging build: `episode-title-20261203-6efe69e`.

Headings such as a work title followed by `第1集` now delimit individual
episodes. The parser preserves the title and each episode's source, while
the regression checks retain dialogue and action lines within their episode.
The supplied ten-episode TXT parses into episodes 1 through 10.

The fix was cherry-picked onto the actual staging baseline. The candidate
image overlays only `backend/app/creation_routes.py` on the pinned staging
image; it does not replace staging contracts, settlement or provider code
with the production branch's implementation.

Verification completed on 2026-12-03, Asia/Shanghai:

- Nine creation regression tests passed locally and in the candidate image
  with networking disabled and a disposable data directory.
- A synthetic backend check verified first-episode generation, regeneration
  of that same episode, and generation of episodes two and three. Each model
  invocation receives only the selected episode in its current source field.
- UI interaction checks covered both three-episode and single-episode inputs:
  first generation uses episode one, regeneration remains on that episode,
  next advances through remaining episodes, and exhausting the input displays
  an empty source with import/paste/system-source controls and makes no
  further generation request.
- The running container successfully parsed ten title-prefixed episodes.
- Public `https://test.jubianbian.com/api/health` returned the expected staging
  build. Public creation.js matches the verified branch and running container
  byte for byte.
- The switch checked for active video/creation/adaptation work under the
  SQLite writer lock. Effective settings, mount properties and ports were
  preserved. Mount comparisons are independent of Docker's list ordering.
- The production container id, image and start time remained unchanged.

Existing saved projects retain their previously stored segmentation. To
apply the corrected heading recognition to a previously imported document,
import the original document into a new creation project.

Private deployment evidence and regression output:
`/opt/jbb-staging-episode-title-20261203-6efe69e/deployment.json` and
`regression.log`. The staging Compose overlay is
`/opt/jubianbian-staging/release-episode-title-20261203-6efe69e.yml`.
