# Account video pricing verification

Production verified on December 4, 2026 at 09:30:22 Asia/Shanghai
(`2026-12-04T01:30:22.279633+00:00`).

- Pushed application and release-helper revision:
  `3191cf34d96bc02798fc9f1b6b93325531e90423`.
- Production build: `account-video-pricing-20261204-3191cf3`.
- Previous build: `creation-episodes-production-20261203-56cd7d3`.
- Three privately specified accounts now have video recognition prices of
  8 points/minute. Their email addresses and account identifiers are retained
  only in private server receipts, outside Git.
- Other accounts retain the existing language prices: pure Chinese 5,
  English-related recognition 8 points/minute.

The additive nullable account price is read for direct-upload reservations,
single uploads, multipart batches, and paid owner/admin retries. Profile data
provides account prices for upload estimates. Each task retains its captured
price for history and refunds; paid retries capture the owner's current price.
Custom creation prices and implementation are unchanged.

Verification:

- Local backend regressions: 89 passed, including account prices, all six
  language pairs across three transports, balance checks, round-once batch
  billing, historical prices, retry accounting, idempotent refunds, creation
  and provider transport/recovery.
- Release account-identity and schema guards: 3 passed.
- Frontend pricing, workspace navigation, batch upload, user review and admin
  ledger checks passed; JavaScript/Python syntax and Git whitespace checked.
- The exact candidate image repeated all 89 backend tests with networking
  disabled, then passed health/authentication checks in a private staging
  service with independent disposable data.
- Full application manifests confirmed only `pricing.py`, `auth_store.py`,
  `routes.py` and `web-staging/js/app.js` changed in the production image.
- The switch checked that video and creation queues were idle under the
  database writer lock, stopped the old service and backed up SQLite and source.
- The database transaction checked all three email/name identities, changed
  exactly three account prices, and verified all account balances were unchanged.
  No historical task or ledger update was issued.
- The running production code verified the three account prices and profile
  payloads; all other accounts retained default prices. A subsequent read-only
  query confirmed the three intended identities and their stored rates.
- Public health/build and served application assets passed. Effective service
  settings, mounts and ports were preserved. The existing staging service's
  fingerprint remained unchanged.

Private server evidence:

- `/opt/jubianbian-account-video-pricing-20261204-3191cf3/`: `prepared.json`,
  `regression.log`, `deployment.json`, source backups and `backup/before.sqlite3`.
- `/opt/jbb-account-pricing-runner-3191cf3/`: private target JSON, Git fetch,
  preparation and deployment logs.

The deployment receipt has `verified`, `publicHealthVerified`,
`publicAssetsVerified` and `stagingUnchanged` set to true. `livePricing` reports
three target accounts at rate 8 and all other accounts at their default prices.
