"""Durable database-backed task worker."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
import sqlite3

from .auth_store import db, now_iso
from .config import UPLOAD_RESERVATION_TTL_SECONDS, WORKER_CONCURRENCY
from .logging_setup import logger, safe_error_text
from .processing import _refund_task_once, process_task
from .rechecks import restore_recheck_snapshot_with_connection
from .storage import delete_media, media_info
from .task_store import (
    batch_is_paused,
    finalize_ready_batches,
    finish_task_upload,
    purge_deleted_tasks,
    record_task_event,
    record_task_events,
    reconcile_batch_character_continuity,
)


def _claim_next_task(connection, active_users: Counter, last_user: str | None):
    """Choose a least-occupied ready user, rotating ties; FIFO within each user."""
    connection.execute("BEGIN IMMEDIATE")
    # Preserve FIFO scheduling while letting every available worker slot claim
    # a different episode. Character continuity uses completed episodes as
    # best-effort context and reconciles the batch after generation; recognition
    # itself must remain parallel.
    rows = connection.execute(
        """SELECT task.id, task.user_id
           FROM (SELECT DISTINCT user_id FROM tasks INDEXED BY idx_tasks_ready_user
                 WHERE status = 'queued' AND stage = 'queued') AS owner
           JOIN tasks AS task ON task.id = (
               SELECT ready.id FROM tasks AS ready
               WHERE ready.user_id IS owner.user_id
                 AND ready.status = 'queued' AND ready.stage = 'queued'
               ORDER BY ready.created_at, ready.id LIMIT 1
           )
           ORDER BY task.created_at, task.id"""
    ).fetchall()
    heads = {}
    for row in rows:
        heads.setdefault(str(row["user_id"] or ""), row)
    if not heads:
        return None
    minimum = min(active_users[user] for user in heads)
    candidates = sorted(user for user in heads if active_users[user] == minimum)
    user = next((user for user in candidates if last_user is None or user > last_user), candidates[0])
    row = heads[user]
    claimed = connection.execute(
        "UPDATE tasks SET status = 'running', stage = 'queued', updated_at = ? WHERE id = ? AND status = 'queued' AND stage = 'queued'",
        (now_iso(), row["id"]),
    ).rowcount
    return (row["id"], user) if claimed == 1 else None


async def _accept_completed_upload(row) -> bool:
    """Queue an object upload whose browser-side completion call was lost."""
    info = await asyncio.to_thread(media_info, row["stored_path"])
    if not info or int(info.get("size") or 0) != int(row["file_size"] or 0):
        return False
    with db() as connection:
        return finish_task_upload(connection, row["id"],
                                  expected_updated_at=row["updated_at"]) is not None


async def _reconcile_completed_uploads() -> int:
    with db() as connection:
        try:
            rows = connection.execute(
                """SELECT id, stored_path, file_size, updated_at FROM tasks
                   WHERE status IN ('queued', 'paused') AND stage = 'uploading' AND stored_path LIKE 's3://%'
                   ORDER BY created_at DESC LIMIT 200"""
            ).fetchall()
        except sqlite3.OperationalError as exc:
            # A few maintenance/test databases intentionally expose only the
            # queue columns. They have no object uploads to reconcile.
            if "no such column" in str(exc).lower():
                return 0
            raise
    semaphore = asyncio.Semaphore(8)

    async def reconcile(row) -> bool:
        async with semaphore:
            return await _accept_completed_upload(row)

    return sum(await asyncio.gather(*(reconcile(row) for row in rows))) if rows else 0


async def _expire_incomplete_uploads() -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=UPLOAD_RESERVATION_TTL_SECONDS)).isoformat()
    with db() as connection:
        rows = connection.execute(
            """SELECT id, user_id, stored_path, file_size, credits_used, batch_id, updated_at
               FROM tasks WHERE status IN ('queued', 'paused') AND stage = 'uploading' AND created_at < ?""",
            (cutoff,),
        ).fetchall()
    for row in rows:
        if await _accept_completed_upload(row):
            continue
        completed = now_iso()
        with db() as connection:
            claimed = connection.execute(
                "UPDATE tasks SET status = 'failed', stage = 'failed', progress_percent = 100, error = ?, completed_at = ?, updated_at = ? WHERE id = ? AND status IN ('queued', 'paused') AND stage = 'uploading'",
                ("视频上传超时，已退回本集积分", completed, completed, row["id"]),
            ).rowcount
            if claimed != 1:
                continue
            _refund_task_once(row["id"], row["user_id"], int(row["credits_used"] or 0), connection=connection)
            record_task_events(connection, [dict(task_id=row["id"], event_type="upload_expired",
                message="视频上传超时，已退回本集积分", status="failed", stage="failed", progress_percent=100)])
        try:
            await asyncio.to_thread(delete_media, row["stored_path"])
        except Exception:
            logger.warning("upload_expiry_delete_failed task_id=%s", row["id"])
        if row["batch_id"]:
            try:
                await asyncio.to_thread(reconcile_batch_character_continuity, row["batch_id"])
            except Exception:
                logger.warning("batch_character_continuity_failed batch_id=%s task_id=%s", row["batch_id"], row["id"])


def _recover_unexpected_task_exit(task_id: str, error: BaseException | None) -> None:
    detail = safe_error_text(error) if error else "task cancelled"
    retry_message = "处理进程意外中断，任务已自动重新排队。"
    failure_message = "任务处理意外中断。为避免重复调用，系统已停止自动重试并退回本集积分，请重新提交。"
    outcome = None
    task = None
    with db() as connection:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        task = connection.execute(
            "SELECT * FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not task or task["status"] != "running":
            return
        stage = str(task["stage"] or "")
        attempts = int(task["attempts"] or 0)
        if stage in {"queued", "probing"} and attempts < 2:
            retry_status = ("paused" if "batch_id" in task.keys() and task["batch_id"]
                            and batch_is_paused(connection, task_id) else "queued")
            changed = connection.execute(
                """UPDATE tasks SET status = ?, stage = ?, progress_percent = 4, attempts = ?, error = ?,
                   updated_at = ? WHERE id = ? AND status = 'running' AND stage = ?""",
                (retry_status, retry_status, attempts + 1, retry_message, now_iso(), task_id, stage),
            ).rowcount
            outcome = "retry" if changed == 1 else None
        elif restore_recheck_snapshot_with_connection(
            connection,
            task_id,
            resolution="failed_restored",
            allowed_statuses=("running",),
        ):
            outcome = "restored"
        else:
            completed = now_iso()
            changed = connection.execute(
                "UPDATE tasks SET status = 'failed', stage = 'failed', progress_percent = 100, error = ?, completed_at = ?, updated_at = ? WHERE id = ? AND status = 'running'",
                (failure_message, completed, completed, task_id),
            ).rowcount
            if changed == 1:
                if task["user_id"] and int(task["credits_used"] or 0) > 0:
                    _refund_task_once(
                        task_id,
                        task["user_id"],
                        int(task["credits_used"] or 0),
                        connection=connection,
                    )
                outcome = "failed"

    if outcome == "retry":
        record_task_event(task_id, "worker_recovered", retry_message, status=retry_status, stage=retry_status, progress_percent=4)
        logger.warning("worker_task_recovered task_id=%s outcome=retry stage=%s error=%s", task_id, stage, detail)
    elif outcome == "restored":
        record_task_event(task_id, "worker_recovered", "复核处理意外中断，已恢复上次完成版本。", status="done", stage="done", progress_percent=100)
        logger.error("worker_task_recovered task_id=%s outcome=restored stage=%s error=%s", task_id, stage, detail)
    elif outcome == "failed":
        record_task_event(task_id, "worker_interrupted", failure_message, status="failed", stage="failed", progress_percent=100)
        logger.error("worker_task_recovered task_id=%s outcome=failed stage=%s error=%s", task_id, stage, detail)

    # The last batch episode may reach a terminal state through crash recovery
    # rather than the normal processing path. Run the same one-time naming
    # reconciliation after recovery so those scripts are still corrected.
    batch_id = task["batch_id"] if task and "batch_id" in task.keys() else None
    if outcome in {"failed", "restored"} and batch_id:
        try:
            changes = reconcile_batch_character_continuity(batch_id)
            if changes:
                logger.info(
                    "batch_character_continuity batch_id=%s task_id=%s changes=%s",
                    batch_id,
                    task_id,
                    changes,
                )
        except Exception as continuity_error:  # pragma: no cover - defensive persistence boundary
            logger.warning(
                "batch_character_continuity_failed batch_id=%s task_id=%s error=%s",
                batch_id,
                task_id,
                safe_error_text(continuity_error),
            )


async def run_worker() -> None:
    pending_recoveries: dict[str, tuple[BaseException, int, float]] = {}
    recovery_scan_complete = False
    active: set[asyncio.Task] = set()
    task_users: dict[asyncio.Task, tuple[str, str]] = {}
    active_users: Counter = Counter()
    last_user = None
    last_upload_cleanup = 0.0
    last_batch_finalization = float("-inf")
    deletion_work: asyncio.Task | None = None
    finalization_work: asyncio.Task | None = None
    while True:
        now = asyncio.get_running_loop().time()
        if not recovery_scan_complete:
            try:
                with db() as connection:
                    abandoned = connection.execute(
                        "SELECT id FROM tasks WHERE status = 'running' ORDER BY updated_at, id"
                    ).fetchall()
            except Exception:
                logger.exception("worker_startup_recovery_scan_failed retry_in=1")
                await asyncio.sleep(1)
                continue
            if abandoned:
                logger.warning("worker_startup_recovering count=%s", len(abandoned))
            pending_recoveries = {
                str(row["id"]): (RuntimeError("worker restarted"), 0, 0.0)
                for row in abandoned
            }
            recovery_scan_complete = True
        for task_id, (task_error, failures, retry_at) in list(pending_recoveries.items()):
            if now < retry_at:
                continue
            try:
                _recover_unexpected_task_exit(task_id, task_error)
            except Exception:
                failures += 1
                delay = min(30, 2 ** min(failures, 5))
                pending_recoveries[task_id] = (task_error, failures, now + delay)
                logger.exception(
                    "worker_recovery_failed task_id=%s attempt=%s retry_in=%s",
                    task_id,
                    failures,
                    delay,
                )
            else:
                pending_recoveries.pop(task_id, None)
        if now - last_batch_finalization >= 5:
            last_batch_finalization = now
            if finalization_work is None or finalization_work.done():
                if finalization_work is not None and not finalization_work.cancelled() and finalization_work.exception():
                    logger.error("worker_batch_finalization_failed retry_in=5", exc_info=finalization_work.exception())
                finalization_work = asyncio.create_task(asyncio.to_thread(finalize_ready_batches))
            if deletion_work is None or deletion_work.done():
                if deletion_work is not None and not deletion_work.cancelled() and deletion_work.exception():
                    logger.error("worker_task_purge_failed", exc_info=deletion_work.exception())
                active_ids = {task_id for task_id, _ in task_users.values()}
                deletion_work = asyncio.create_task(asyncio.to_thread(purge_deleted_tasks, active_ids))
        if now - last_upload_cleanup >= 60:
            last_upload_cleanup = now
            try:
                recovered = await _reconcile_completed_uploads()
                if recovered:
                    logger.info("worker_upload_reconciled count=%s", recovered)
                await _expire_incomplete_uploads()
            except Exception:
                logger.exception("worker_upload_cleanup_failed retry_in=60")
        while len(active) < WORKER_CONCURRENCY:
            try:
                with db() as connection:
                    claimed = _claim_next_task(connection, active_users, last_user)
            except Exception:
                logger.exception("worker_queue_poll_failed retry_in=1")
                break
            if not claimed:
                break
            task_id, user = claimed
            task = asyncio.create_task(process_task(task_id))
            active.add(task)
            task_users[task] = (task_id, user)
            active_users[user] += 1
            last_user = user
        if active:
            # Uploads finish independently of running recognizers. Refill free
            # slots while they run rather than waiting minutes for one to end.
            done, active = await asyncio.wait(active, timeout=1.0, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task_id, user = task_users.pop(task)
                active_users[user] -= 1
                if task.cancelled():
                    pending_recoveries[task_id] = (RuntimeError("task cancelled"), 0, 0.0)
                    continue
                error = task.exception()
                if error:
                    logger.error("worker_task_crashed task_id=%s error=%s", task_id, safe_error_text(error))
                    pending_recoveries[task_id] = (error, 0, 0.0)
        else:
            await asyncio.sleep(1)
