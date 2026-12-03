# Creation episode-title production release

Verified production deployment on December 3, 2026 at 11:01:24 Asia/Shanghai
(`2026-12-03T03:01:24.787700+00:00`).

- Application revision: `8a8760b23e8a4ab1064e721b100ddd943d3e8f5a`.
- Pushed deployment-helper revision:
  `56cd7d359f92a824c7f7ac9df564113705e83648`.
- Production build: `creation-episodes-production-20261203-56cd7d3`.
- Previous production application:
  `1af8f572ad3c8d0cb96b152742a028b304e4a354`, build
  `custom-creation-production-20261202-1af8f57`.
- Staging-verified parser revision:
  `6efe69ebcea1dbbbd2b56eef0541e9d23f114072`.

## Scope

The production image changes only `backend/app/creation_routes.py`, over the
pinned previous production image. Episode headings prefixed with a work title,
such as `星河测试 第1集`, are now recognized. Dialogue and action lines containing
episode references remain in their episode rather than creating false boundaries.
The production parser patch is identical to the verified staging parser patch.

Complete application-file manifests confirmed the one-file scope. Providers,
video workers, pricing, schema, UI and adaptation implementation were not changed.
The effective Compose configuration differs only in image and build label;
other environment values, mounts and published ports match the prior container.
The normal staging service fingerprint remained unchanged.

## Verification

- Local targeted backend regressions: 33 tests passed, covering creation,
  creation transport, language pricing, and Ark transport/recovery.
- The exact candidate image repeated all 33 tests with network disabled.
- The same image passed a private staging canary's health and API checks before
  the production switch.
- Local synthetic creation checks covered first episode, current-episode
  regeneration, and selection of subsequent source episodes. Frontend checks
  covered one- and three-episode sequencing and existing navigation behavior.
- The production container is running and healthy. Public health reports the
  expected production build. Creation authentication and the existing unavailable
  adaptation route passed the release checks.
- Served creation JavaScript, application CSS and index hashes match the previous
  production assets.
- A post-deployment check executed the live container's parser on ten synthetic
  work-title-prefixed episodes. All ten were split correctly, each retained its
  own action and dialogue markers, and no markers leaked into another episode.
  This check used synthetic text without a model request or business-data edits.

## Switch protection and evidence

The first switch attempt detected an active video task and deferred before
stopping production. The watcher waited until the task completed, then ran the
verified release helper once. The final idle check ran under the SQLite writer
lock before stopping the old container. Source and SQLite backups were saved
before the successful switch.

Private server evidence:

- Release directory:
  `/opt/jubianbian-creation-episodes-production-20261203-56cd7d3/`.
- `prepared.json`: candidate image identity, manifests and canary verification.
- `regression.log`: 33 tests passed.
- `deployment.json`: `verified`, `checksPassed`, `stagingCanaryVerified`,
  `publicHealthVerified`, `publicAssetsUnchanged` and `stagingUnchanged` are true;
  `onlyChangedFile` is `backend/app/creation_routes.py`.
- `backup/creation_routes.py` and `backup/before.sqlite3`: prior source and
  production database backup.
- Runner logs in `/opt/jbb-episode-runner-56cd7d3/` include the initial deferral,
  idle watcher and successful `deploy-after-idle.log` (`DEPLOY_EXIT 0`).

Existing projects retain their saved segmentation. To apply the corrected
splitting to previously imported text, create a new project and reimport the
source. Refresh the browser before starting the new project. No existing project
was automatically rewritten.
