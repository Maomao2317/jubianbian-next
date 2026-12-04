# Compatible GPU OCR transport restored — 2026-12-04

Repair revision: `5c7be8e470ca08397c3be5ec70b47e797a0c494d` (pushed before deployment).
Runtime build remains `account-video-pricing-20261204-3191cf3`.

## Problem and change

Production selected `/ocr/pages`, which the deployed GPU service returned as
HTTP 404. This triggered CPU fallback and additional OCR waiting time. The
existing `/ocr` video endpoint successfully recognized the diagnostic sample.

The repair sets only `JBB_OCR_REMOTE_PAGE_TRANSPORT=0`, pinning the existing
production image. Application code, models, frame sampling and quality settings
remain the same.

## Safe rollout

- The pushed repair script verified the existing image with the compatible
  setting in a private staging canary before changing production.
- The deployment waited for queued, running, uploading, finalizing, paused
  uploads and active creation work to finish, then checked the idle state under
  a database write lock before stopping the application.
- Production started at **2026-12-04 15:10:36 Asia/Shanghai**. Deployment
  verification completed at **15:10:39**.
- The deployment receipt confirms an unchanged image, mounts and port bindings,
  the single environment-setting change, and an unchanged staging service.

Private server receipts (not committed):

- `/opt/jbb-gpu-video-restore-20261204-5c7be8e/deployment.json`
- `/opt/jbb-gpu-video-restore-20261204-5c7be8e/post-verification.json`

## Post-deployment acceptance

Checks completed by **2026-12-04 15:36:11 Asia/Shanghai**:

| Check | Observed result |
| --- | --- |
| Production setting | Page transport disabled; compatible `/ocr` selected |
| Public health | `https://jubianbian.com/api/health` returned `status=ok` |
| GPU OCR | Three-second synthetic H.264 sample; `paddleocr-gpu`; 13 frames, complete sampling; expected test text recognized; 0.658 seconds |
| GPU ASR | Approximately 80-second audio sample; `faster-whisper-gpu`; 1,281,393 samples at 16 kHz, complete sampling; 21 transcript segments; 1.435 seconds |
| Service identity | Production and staging container fingerprints match the deployment receipt; no further restart during these checks |

These are bounded service checks, not an end-to-end task throughput benchmark.
Diagnostics queried business records read-only and did not retry tasks or change
task status, credits or ledger entries. Temporary media materializations were
cleaned. One separate diagnostic source download failed; it did not requeue a
business task.

## Remaining source compatibility issue

Two tasks inspected after the switch failed video preprocessing. Both source
files carry video tag `bvc2`; FFprobe could not identify a video decoder, and a
one-frame FFmpeg decode failed with exit code 234. The compatible GPU endpoint
works for decodable H.264 input, but this repair does not add a `bvc2` decoder.
These files require a decodable source, such as an H.264 export, before retrying.

Both inspected task records had `credits_used=0`. This confirms their current
charged-task units are zero; no manual refund or retry was performed. No task
identifiers, source URLs, transcripts or credentials are included in this record.
