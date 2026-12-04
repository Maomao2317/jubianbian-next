"""FastAPI route handlers grouped by authentication, health, and tasks."""

from __future__ import annotations

import asyncio
import json
import math
import mimetypes
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import BackgroundTasks, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response

from .auth_store import (
    _get_user_by_id,
    _auth_code_retry_after,
    _invalidate_auth_code,
    _issue_auth_code,
    _password_hash,
    _password_matches,
    _set_session,
    _token_hash,
    _user_payload,
    _verify_auth_code,
    current_user,
    db,
    now_iso,
)
from .config import (
    ADMIN_EMAILS,
    APP_STARTED_MONOTONIC,
    BUILD_VERSION,
    AUTH_ALLOW_DEV_CODE,
    AUTH_CODE_RESEND_SECONDS,
    AUTH_CODE_TTL_SECONDS,
    JBB_ENVIRONMENT,
    MAX_DURATION_MINUTES,
    MAX_DURATION_SECONDS,
    MAX_UPLOAD_BYTES,
    ARK_MIN_GROSS_MARGIN_RATIO,
    POINTS_PER_MINUTE,
    POINTS_PER_YUAN,
    QUEUE_MAX_WAIT_MINUTES,
    REGISTER_POINTS,
    PASSWORD_DIGIT_RE,
    PASSWORD_LETTER_RE,
    PASSWORD_MIN_LENGTH,
    REQUEST_ID,
    SESSION_COOKIE,
    TENCENTCLOUD_SES_FROM_EMAIL,
    TENCENTCLOUD_SES_TEMPLATE_ID,
    UPLOAD_DIR,
)
from .billing import fetch_monthly_ark_cost
from .pricing import language_rate
from .ledger_summary import ledger_components, ledger_totals
from .logging_setup import _email_log_id, logger, safe_error_text
from .media import (
    default_batch_title,
    episode_sort_key,
    probe_duration,
    safe_filename,
    title_from_filename,
    title_with_episode,
    is_default_batch_title,
)
from .processing import _refund_task_once
from .rechecks import (
    create_recheck_snapshot,
    mark_recheck_resolved,
    pending_recheck_snapshot,
    restore_recheck_snapshot,
)
from .script import has_screenplay_body, quality_gate, script_to_markdown
from .user_view import user_events, user_task
from .storage import (
    delete_media,
    is_object_uri,
    local_upload_path,
    media_exists,
    media_info,
    object_storage_enabled,
    object_uri,
    presigned_put,
)


def _required_languages(source_language: Any, output_language: Any) -> tuple[str, str]:
    source = str(source_language or "").strip()
    output = str(output_language or "").strip()
    if source not in {"zh", "en"}:
        raise HTTPException(status_code=400, detail="请选择原剧语言")
    if output not in {"zh", "en", "both"}:
        raise HTTPException(status_code=400, detail="请选择生成剧本语言")
    return source, output
from .task_store import (
    finish_task_upload,
    get_task,
    record_task_event,
    record_task_events,
    row_to_task,
    task_events,
    task_row,
    update_task,
)

# Route handlers stay thin: validation and HTTP translation live here, while
# persistence, providers, and script processing remain in their own modules.
# Handlers only persist queued jobs. Starting recognition here would race
# the durable worker's atomic claim and bypass its concurrency limits.

# Health and operational visibility
def health() -> Any:
    try:
        with db() as connection:
            connection.execute("SELECT 1").fetchone()
        return {
            "status": "ok",
            "environment": JBB_ENVIRONMENT,
            "build": BUILD_VERSION,
            "uptimeSec": round(time.monotonic() - APP_STARTED_MONOTONIC, 1),
            "timestamp": now_iso(),
        }
    except sqlite3.Error as exc:
        logger.exception("health_degraded error=%s", safe_error_text(exc))
        return JSONResponse(status_code=503, content={"status": "degraded", "environment": JBB_ENVIRONMENT})


def metrics() -> dict[str, Any]:
    # This endpoint is polled by the local staging monitor without a user
    # session. Do not expose global task counts, provider configuration, or
    # log sizes to the public internet; the authenticated admin overview owns
    # that operational data.
    return {
        "status": "ok",
        "environment": JBB_ENVIRONMENT,
        "uptimeSec": round(time.monotonic() - APP_STARTED_MONOTONIC, 1),
        "timestamp": now_iso(),
    }


def _queue_summary(connection: sqlite3.Connection, additional_minutes: int = 0) -> dict[str, Any]:
    """Estimate backlog time using the same worker concurrency as the runner."""
    from .config import WORKER_CONCURRENCY

    rows = connection.execute(
        "SELECT status, estimated_minutes, progress_percent FROM tasks WHERE status IN ('queued', 'running')"
    ).fetchall()
    workload = 0.0
    queued_count = 0
    running_count = 0
    for row in rows:
        minutes = max(1.0, float(row["estimated_minutes"] or 1))
        if row["status"] == "running":
            running_count += 1
            workload += minutes * max(0.05, 1 - float(row["progress_percent"] or 0) / 100)
        else:
            queued_count += 1
            workload += minutes
    workload += max(0, int(additional_minutes or 0))
    wait_minutes = int((workload + WORKER_CONCURRENCY - 1) // WORKER_CONCURRENCY)
    return {
        "waitMinutes": wait_minutes,
        "waitHours": round(wait_minutes / 60, 1),
        "blocked": wait_minutes > QUEUE_MAX_WAIT_MINUTES,
        "thresholdMinutes": QUEUE_MAX_WAIT_MINUTES,
        "workerConcurrency": WORKER_CONCURRENCY,
        "queuedCount": queued_count,
        "runningCount": running_count,
    }


def _charge_user(
    connection: sqlite3.Connection,
    user_id: str,
    minutes: int,
    points_per_minute: int = POINTS_PER_MINUTE,
) -> tuple[int, float] | None:
    """Atomically reserve points and return the resulting balance.

    The conditional UPDATE prevents two concurrent uploads from spending the
    same balance.  Callers run this inside their task transaction so a later
    insert/update failure rolls the charge back together with the task.
    """
    charge_points = max(0, int(minutes)) * points_per_minute
    row = connection.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row or charge_points > int(row["credits"] or 0):
        return None
    changed = connection.execute(
        "UPDATE users SET credits = credits - ? WHERE id = ? AND credits >= ?",
        (charge_points, user_id, charge_points),
    ).rowcount
    if changed != 1:
        return None
    balance_after = round(float(connection.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()["credits"]), 1)
    return charge_points, balance_after


def _allocate_batch_billing_minutes(prepared: list[dict[str, Any]], total_minutes: int) -> None:
    """Distribute one batch bill across its task rows without rounding twice.

    ``estimated_minutes`` remains a per-file queue estimate, but credits are
    billed from the batch's aggregate duration.  The largest-remainder
    allocation keeps the per-task refunds and the task detail display exactly
    consistent with the one ledger charge, including batches whose total is
    just under a minute boundary.
    """
    if not prepared:
        return
    total_duration = sum(max(0.0, float(item.get("duration") or 0)) for item in prepared)
    if total_duration <= 0:
        shares = [1 / len(prepared)] * len(prepared)
    else:
        shares = [max(0.0, float(item.get("duration") or 0)) / total_duration for item in prepared]
    exact = [share * max(0, int(total_minutes)) for share in shares]
    allocated = [int(value) for value in exact]
    remaining = max(0, int(total_minutes) - sum(allocated))
    remainders = sorted(
        range(len(prepared)),
        key=lambda index: (exact[index] - allocated[index], -int(prepared[index].get("input_index") or index)),
        reverse=True,
    )
    for index in remainders[:remaining]:
        allocated[index] += 1
    for item, minutes in zip(prepared, allocated):
        item["billing_minutes"] = minutes


def queue_summary(request: Request) -> dict[str, Any]:
    user = current_user(request)
    with db() as connection:
        # A normal account should not learn the size or progress of another
        # account's queue. Upload admission still uses the global queue below.
        rows = connection.execute(
            "SELECT status, estimated_minutes, progress_percent FROM tasks WHERE user_id = ? AND status IN ('queued', 'running')",
            (user["id"],),
        ).fetchall()
        workload = 0.0
        queued_count = 0
        running_count = 0
        for row in rows:
            minutes = max(1.0, float(row["estimated_minutes"] or 1))
            if row["status"] == "running":
                running_count += 1
                workload += minutes * max(0.05, 1 - float(row["progress_percent"] or 0) / 100)
            else:
                queued_count += 1
                workload += minutes
        from .config import WORKER_CONCURRENCY
        wait_minutes = int((workload + WORKER_CONCURRENCY - 1) // WORKER_CONCURRENCY)
        return {
            "waitMinutes": wait_minutes,
            "waitHours": round(wait_minutes / 60, 1),
            "blocked": wait_minutes > QUEUE_MAX_WAIT_MINUTES,
            "thresholdMinutes": QUEUE_MAX_WAIT_MINUTES,
            "workerConcurrency": WORKER_CONCURRENCY,
            "queuedCount": queued_count,
            "runningCount": running_count,
        }


# Authentication and account lifecycle
async def request_auth_code(request: Request) -> dict[str, Any]:
    payload = await request.json()
    email = str(payload.get("email") or "").strip().lower()
    purpose = str(payload.get("purpose") or "register").strip().lower()
    if purpose not in {"register", "reset"}:
        raise HTTPException(status_code=400, detail="验证码用途不正确")
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=400, detail="请输入正确的邮箱地址")
    with db() as connection:
        exists = connection.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone()
    if purpose == "register" and exists:
        raise HTTPException(status_code=409, detail="该邮箱已注册，请直接登录")
    if purpose == "reset" and not exists:
        raise HTTPException(status_code=404, detail="该邮箱尚未注册")
    retry_after = _auth_code_retry_after(email, purpose)
    if retry_after:
        raise HTTPException(
            status_code=429,
            detail=f"验证码已发送，请 {retry_after} 秒后再试",
            headers={"Retry-After": str(retry_after)},
        )
    code, delivered = await asyncio.to_thread(_issue_auth_code, email, purpose)
    result: dict[str, Any] = {
        "message": "验证码已发送，请查收邮箱",
        "expiresIn": AUTH_CODE_TTL_SECONDS,
        "resendAfter": AUTH_CODE_RESEND_SECONDS,
        "delivery": "tencent_ses" if delivered else "development_fallback",
    }
    # With no Tencent Cloud credentials, expose a one-time code for local smoke tests.
    # Production deployments should always configure Tencent Cloud SES and sender.
    if not delivered and not AUTH_ALLOW_DEV_CODE:
        await asyncio.to_thread(_invalidate_auth_code, email, purpose)
        raise HTTPException(status_code=503, detail="邮件服务暂未配置，请联系管理员")
    if not delivered:
        result["message"] = "腾讯云邮件服务尚未配置，已生成开发验证码"
        result["devCode"] = code
        logger.warning("tencentcloud_ses_dev_fallback email_id=%s purpose=%s", _email_log_id(email), purpose)
    return result


async def register(request: Request) -> JSONResponse:
    payload = await request.json()
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    name = str(payload.get("name") or "").strip()[:40]
    code = str(payload.get("code") or "").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=400, detail="请输入正确的邮箱地址")
    if (
        len(password) < PASSWORD_MIN_LENGTH
        or not PASSWORD_LETTER_RE.search(password)
        or not PASSWORD_DIGIT_RE.search(password)
    ):
        raise HTTPException(status_code=400, detail="密码至少 8 位，且必须同时包含字母和数字")
    if not name:
        name = email.split("@", 1)[0][:40] or "剧编编用户"
    if not re.fullmatch(r"\d{6}", code) or not _verify_auth_code(email, "register", code):
        raise HTTPException(status_code=400, detail="验证码错误或已过期")
    user_id = f"user-{uuid.uuid4().hex}"
    created = now_iso()
    try:
        with db() as connection:
            connection.execute(
                "INSERT INTO users(id, email, password_hash, name, credits, plan, created_at, role) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                # Testing mode: keep newly registered accounts unblocked while
                # screenplay quality is being evaluated in both environments.
                (user_id, email, _password_hash(password), name, REGISTER_POINTS, "体验版", created, "admin" if email in ADMIN_EMAILS else "user"),
            )
            connection.execute(
                "INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, REGISTER_POINTS, REGISTER_POINTS, "grant", "新用户注册赠送 25 积分", created),
            )
            user = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="该邮箱已注册，请直接登录")
    response = JSONResponse(_user_payload(user))
    _set_session(response, user_id)
    return response


async def login(request: Request) -> JSONResponse:
    payload = await request.json()
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    with db() as connection:
        user = connection.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not user or not _password_matches(password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="邮箱或密码不正确")
    if "is_active" in user.keys() and not user["is_active"]:
        raise HTTPException(status_code=403, detail="account disabled")
    with db() as connection:
        connection.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_iso(), user["id"]))
        user = connection.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
    response = JSONResponse(_user_payload(user))
    _set_session(response, user["id"])
    return response


async def reset_password(request: Request) -> JSONResponse:
    payload = await request.json()
    email = str(payload.get("email") or "").strip().lower()
    password = str(payload.get("password") or "")
    code = str(payload.get("code") or "").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=400, detail="请输入正确的邮箱地址")
    if (
        len(password) < PASSWORD_MIN_LENGTH
        or not PASSWORD_LETTER_RE.search(password)
        or not PASSWORD_DIGIT_RE.search(password)
    ):
        raise HTTPException(status_code=400, detail="密码至少 8 位，且必须同时包含字母和数字")
    if not re.fullmatch(r"\d{6}", code) or not _verify_auth_code(email, "reset", code):
        raise HTTPException(status_code=400, detail="验证码错误或已过期")
    with db() as connection:
        user = connection.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
        if not user:
            raise HTTPException(status_code=404, detail="该邮箱尚未注册")
        connection.execute("UPDATE users SET password_hash = ? WHERE id = ?", (_password_hash(password), user["id"]))
        connection.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
    return {"message": "密码已重置，请使用新密码登录"}


def logout(request: Request) -> Response:
    token = request.cookies.get(SESSION_COOKIE, "").strip()
    if token:
        with db() as connection:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE)
    return response


def profile(request: Request) -> dict[str, Any]:
    return _user_payload(current_user(request))


def user_credit_ledger(request: Request, limit: int = Query(100, ge=1, le=200)) -> dict[str, Any]:
    user = current_user(request)
    with db() as connection:
        rows = connection.execute(
            "SELECT id, amount, balance_after, entry_type, reason, created_at FROM credit_ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user["id"], limit),
        ).fetchall()
    return {"balance": int(user["credits"]), "items": [dict(row) for row in rows]}


# Administrator console APIs.  The console deliberately exposes operational
# controls only; invitation/code management and product analytics are kept for
# a later phase.
def _require_admin(request: Request) -> sqlite3.Row:
    user = current_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="无管理员权限")
    return user


def _admin_audit(admin_id: str, action: str, target_type: str = "", target_id: str = "", detail: str = "") -> None:
    with db() as connection:
        connection.execute(
            "INSERT INTO admin_audit_logs(admin_user_id, action, target_type, target_id, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (admin_id, action, target_type, target_id, detail[:1000], now_iso()),
        )


_ADMIN_BILLING_CACHE: dict[str, dict[str, Any]] = {}
_ADMIN_BILLING_LOCK = threading.Lock()
_ADMIN_BILLING_TTL_SECONDS = 300


def _refresh_admin_billing_cost(month: str) -> None:
    """Refresh provider billing outside the request path.

    The provider billing endpoint can take several seconds (or time out). The
    admin console should still open from the local usage totals immediately.
    """
    try:
        value = fetch_monthly_ark_cost(month)
    except Exception as exc:  # pragma: no cover - defensive provider boundary
        logger.warning("admin_billing_refresh_failed month=%s error=%s", month, str(exc)[:300])
        value = None
    with _ADMIN_BILLING_LOCK:
        entry = _ADMIN_BILLING_CACHE.setdefault(month, {})
        entry["value"] = value
        entry["updated_at"] = time.monotonic()
        entry["loading"] = False


def _admin_billing_cost(month: str) -> float | None:
    """Return a cached billing value and refresh stale values in the background."""
    now = time.monotonic()
    with _ADMIN_BILLING_LOCK:
        entry = _ADMIN_BILLING_CACHE.get(month)
        if entry and now - float(entry.get("updated_at", 0)) < _ADMIN_BILLING_TTL_SECONDS:
            return entry.get("value")
        if entry and entry.get("loading"):
            return entry.get("value")
        previous = entry.get("value") if entry else None
        _ADMIN_BILLING_CACHE[month] = {
            "value": previous,
            "updated_at": float(entry.get("updated_at", 0)) if entry else 0,
            "loading": True,
        }
    threading.Thread(target=_refresh_admin_billing_cost, args=(month,), name="admin-billing-refresh", daemon=True).start()
    return previous


def admin_overview(request: Request) -> dict[str, Any]:
    _require_admin(request)
    with db() as connection:
        users = connection.execute("SELECT COUNT(*) AS total, SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active, COALESCE(SUM(credits), 0) AS credits FROM users").fetchone()
        task_status = connection.execute("SELECT status, COUNT(*) AS count FROM tasks GROUP BY status").fetchall()
        # API cost belongs to the provider call, not to the user-facing point
        # charge. Include review completions as well as successful tasks.
        usage = connection.execute("SELECT COALESCE(SUM(credits_used), 0) AS used, COALESCE(SUM(api_cost_rmb), 0) AS api_cost FROM tasks WHERE status IN ('done', 'review')").fetchone()
        recent = connection.execute("SELECT t.id, t.user_id, t.title, t.status, t.stage, t.credits_used, t.created_at, COALESCE(u.email, t.user_id, '-') AS email, u.name FROM tasks t LEFT JOIN users u ON u.id = t.user_id ORDER BY t.created_at DESC LIMIT 10").fetchall()
    statuses = {row["status"]: int(row["count"]) for row in task_status}
    # Provider billing is delayed and may be temporarily unavailable; retain
    # the locally recorded amount as a safe fallback in that case.
    billing_month = now_iso()[:7]
    billing_cost = _admin_billing_cost(billing_month)
    return {
        "users": {"total": int(users["total"] or 0), "active": int(users["active"] or 0), "credits": round(float(users["credits"] or 0), 1)},
        "tasks": {"total": sum(statuses.values()), "queued": statuses.get("queued", 0), "running": statuses.get("running", 0), "review": statuses.get("review", 0), "done": statuses.get("done", 0), "failed": statuses.get("failed", 0)},
        "creditsUsed": int(usage["used"] or 0),
        "apiCostRmb": billing_cost if billing_cost is not None else round(float(usage["api_cost"] or 0), 2),
        "apiCostSource": "provider_billing" if billing_cost is not None else "local_records",
        "apiCostMonth": billing_month,
        "recentTasks": [dict(row) for row in recent],
        "sections": {"analytics": False, "funnel": False, "retention": False, "codeManagement": False},
        "timestamp": now_iso(),
    }


def admin_users(request: Request, keyword: str = "", status: str = "all", limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    _require_admin(request)
    clauses: list[str] = []
    params: list[Any] = []
    if keyword.strip():
        clauses.append("(u.email LIKE ? OR u.name LIKE ?)")
        value = f"%{keyword.strip()}%"
        params.extend([value, value])
    if status == "active":
        clauses.append("u.is_active = 1")
    elif status == "disabled":
        clauses.append("u.is_active = 0")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db() as connection:
        total = connection.execute(f"SELECT COUNT(*) AS count FROM users u {where}", params).fetchone()["count"]
        rows = connection.execute(
            f"""SELECT u.id, u.email, u.name, u.role, u.is_active, u.credits, u.plan, u.created_at, u.last_login_at,
                (SELECT COUNT(*) FROM tasks t WHERE t.user_id = u.id) AS task_count,
                CASE WHEN EXISTS (SELECT 1 FROM credit_ledger c WHERE c.user_id = u.id AND c.entry_type = 'consume')
                THEN MAX(0, -(SELECT COALESCE(SUM(c.amount), 0) FROM credit_ledger c
                              WHERE c.user_id = u.id AND c.entry_type IN ('consume', 'refund'))) / ?
                ELSE (SELECT COALESCE(SUM(t.credits_used * t.points_per_minute), 0) / 5.0 FROM tasks t WHERE t.user_id = u.id)
                END AS total_used FROM users u {where} ORDER BY u.created_at DESC, u.id LIMIT ? OFFSET ?""",
            (float(POINTS_PER_MINUTE), *params, limit, offset),
        ).fetchall()
    return {"items": [{**dict(row), "isActive": bool(row["is_active"]), "createdAt": row["created_at"], "lastLoginAt": row["last_login_at"], "taskCount": int(row["task_count"]), "totalUsed": float(row["total_used"])} for row in rows], "total": int(total), "limit": limit, "offset": offset}


async def admin_user_status(request: Request, user_id: str) -> dict[str, Any]:
    admin = _require_admin(request)
    payload = await request.json()
    active_value = payload.get("isActive")
    if not isinstance(active_value, bool):
        raise HTTPException(status_code=400, detail="isActive 必须是布尔值")
    active = active_value
    if user_id == admin["id"] and not active:
        raise HTTPException(status_code=400, detail="不能禁用当前管理员账号")
    with db() as connection:
        row = connection.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="用户不存在")
        connection.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if active else 0, user_id))
        if not active:
            connection.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    _admin_audit(admin["id"], "user_status", "user", user_id, f"isActive={active}")
    return {"id": user_id, "isActive": active}


async def admin_user_credits(request: Request, user_id: str) -> dict[str, Any]:
    admin = _require_admin(request)
    payload = await request.json()
    try:
        rmb_amount = float(payload.get("rmb_amount"))
    except (TypeError, ValueError):
        rmb_amount = 0
    if not math.isfinite(rmb_amount) or rmb_amount <= 0 or rmb_amount > 1_000_000:
        raise HTTPException(status_code=400, detail="人民币金额必须大于 0")
    points_amount = round(rmb_amount * POINTS_PER_YUAN, 1)
    reason = str(payload.get("reason") or "管理员人民币充值")[:200]
    with db() as connection:
        row = connection.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="用户不存在")
        amount = points_amount
        balance = round(float(row["credits"]) + points_amount, 1)
        connection.execute("UPDATE users SET credits = ? WHERE id = ?", (balance, user_id))
        connection.execute("INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, admin_user_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (user_id, amount, balance, "recharge" if amount > 0 else "adjustment", reason, admin["id"], now_iso()))
        connection.execute("INSERT INTO admin_recharge_ledger(user_id, rmb_amount, points_amount, balance_after, admin_user_id, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)", (user_id, rmb_amount, points_amount, balance, admin["id"], reason, now_iso()))
    _admin_audit(admin["id"], "credit_recharge_rmb", "user", user_id, f"rmb={rmb_amount}; points={points_amount}; reason={reason}")
    return {"userId": user_id, "rmbAmount": rmb_amount, "pointsAmount": points_amount, "balance": balance, "reason": reason}


def admin_recharge_ledger(request: Request, keyword: str = "", date_from: str = "", date_to: str = "", limit: int = Query(20, ge=1, le=200), offset: int = Query(0, ge=0), entry_type: str = "all") -> dict[str, Any]:
    _require_admin(request)
    clauses: list[str] = []
    params: list[Any] = []
    if entry_type not in {"all", "recharge", "refund", "consume", "grant", "adjustment", "other"}:
        raise HTTPException(status_code=400, detail="不支持的流水类型")
    if keyword.strip():
        value = f"%{keyword.strip()}%"
        clauses.append("(email LIKE ? OR name LIKE ? OR reason LIKE ?)")
        params.extend([value, value, value])
    if date_from:
        clauses.append("created_at >= ?")
        params.append(f"{date_from}T00:00:00")
    if date_to:
        clauses.append("substr(created_at, 1, 10) <= ?")
        params.append(date_to)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    # Recharge writes both ledgers in one transaction. Show its RMB record once,
    # retaining legacy credit-only recharges when no matching RMB record exists.
    # The two now_iso() calls can differ slightly, including across midnight.
    ledger_cte = """
        WITH ledger AS (
            SELECT r.id, r.user_id, r.rmb_amount, r.points_amount, r.balance_after,
                   r.reason, r.created_at, u.email, u.name, 'recharge' AS entry_type
            FROM admin_recharge_ledger r
            LEFT JOIN users u ON u.id = r.user_id
            UNION ALL
            SELECT c.id, c.user_id, NULL AS rmb_amount, c.amount AS points_amount,
                   c.balance_after, c.reason, c.created_at, u.email, u.name,
                   CASE WHEN c.entry_type IN ('recharge', 'refund', 'consume', 'grant', 'adjustment')
                        THEN c.entry_type ELSE 'other' END AS entry_type
            FROM credit_ledger c
            LEFT JOIN users u ON u.id = c.user_id
            WHERE NOT (c.entry_type = 'recharge' AND EXISTS (
                SELECT 1 FROM admin_recharge_ledger r
                WHERE r.user_id = c.user_id AND r.admin_user_id IS c.admin_user_id
                  AND r.points_amount = c.amount AND r.balance_after = c.balance_after
                  AND r.reason = c.reason
                  AND ABS((julianday(r.created_at) - julianday(c.created_at)) * 86400) <= 1.001
            ))
        )
    """
    with db() as connection:
        rows = connection.execute(
            f"{ledger_cte} SELECT id, user_id, rmb_amount, points_amount, balance_after, reason, created_at, email, name, entry_type FROM ledger{where} ORDER BY created_at DESC, id DESC, entry_type DESC",
            params,
        ).fetchall()
    items = [part for row in rows for part in ledger_components(row)
             if entry_type == "all" or part["entry_type"] == entry_type]
    return {"total": len(items), "items": items[offset:offset + limit], "limit": limit, "offset": offset,
            "summary": ledger_totals(items)}


def admin_user_ledger(request: Request, user_id: str, limit: int = Query(100, ge=1, le=200)) -> list[dict[str, Any]]:
    _require_admin(request)
    with db() as connection:
        rows = connection.execute("SELECT id, amount, balance_after, entry_type, reason, admin_user_id, created_at FROM credit_ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)).fetchall()
    return [dict(row) for row in rows]


def _admin_model_usage(task_rows: list[Any]) -> dict[str, dict[str, Any]]:
    """Aggregate Ark call details without exposing provider credentials."""
    buckets: dict[str, dict[str, Any]] = {
        name: {
            "calls": 0,
            "failed_calls": 0,
            "tasks": set(),
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "api_cost_rmb": 0.0,
            "accounts": set(),
            "estimated": False,
        }
        for name in ("lite", "turbo")
    }

    def family(model: Any) -> str | None:
        value = str(model or "").casefold()
        return "lite" if "lite" in value else "turbo" if "turbo" in value else None

    def add_call(task_id: str, call: dict[str, Any]) -> bool:
        name = family(call.get("model"))
        if not name:
            return False
        bucket = buckets[name]
        bucket["calls"] += 1
        bucket["failed_calls"] += int(call.get("status") == "failed")
        bucket["tasks"].add(task_id)
        account = str(call.get("account") or "")
        if re.fullmatch(r"account-[a-zA-Z0-9-]+", account):
            bucket["accounts"].add(account)
        for key in ("input_tokens", "output_tokens", "total_tokens"):
            value = call.get(key)
            if isinstance(value, (int, float)):
                bucket[key] += int(value)
        cost = call.get("api_cost_rmb")
        if isinstance(cost, (int, float)):
            bucket["api_cost_rmb"] += float(cost)
        bucket["estimated"] = bucket["estimated"] or call.get("cost_source") not in {None, "provider"}
        return True

    for task in task_rows:
        task_id = str(task["id"])
        calls: list[dict[str, Any]] = []
        try:
            quality = json.loads(task["quality_json"] or "{}")
            provider_usage = quality.get("providerUsage") if isinstance(quality, dict) else None
            raw_calls = provider_usage.get("calls") if isinstance(provider_usage, dict) else None
            calls = [call for call in (raw_calls or []) if isinstance(call, dict)]
        except (TypeError, ValueError):
            calls = []
        recorded = False
        for call in calls:
            recorded = add_call(task_id, call) or recorded
        if recorded:
            continue
        # Older completed tasks predate per-call audit data. Their final model
        # and persisted totals remain the best safe fallback.
        fallback = {
            "model": task["model"],
            "input_tokens": task["input_tokens"],
            "output_tokens": task["output_tokens"],
            "total_tokens": task["total_tokens"],
            "api_cost_rmb": task["api_cost_rmb"],
            "cost_source": "legacy_task_total",
            "status": "success",
        }
        add_call(task_id, fallback)

    result: dict[str, dict[str, Any]] = {}
    for name, bucket in buckets.items():
        result[name] = {
            **bucket,
            "tasks": len(bucket["tasks"]),
            "accounts": sorted(bucket["accounts"]),
            "api_cost_rmb": round(bucket["api_cost_rmb"], 6),
        }
    return result


def admin_tasks(request: Request, keyword: str = "", status: str = "all", user_id: str = "", date_from: str = "", date_to: str = "", limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    _require_admin(request)
    clauses: list[str] = []
    params: list[Any] = []
    if keyword.strip():
        clauses.append("(t.title LIKE ? OR t.file_name LIKE ? OR u.email LIKE ? OR u.name LIKE ?)")
        value = f"%{keyword.strip()}%"
        params.extend([value, value, value, value])
    if status == "running":
        clauses.append("t.status IN ('running', 'finalizing')")
    elif status != "all":
        clauses.append("t.status = ?"); params.append(status)
    if user_id:
        clauses.append("t.user_id = ?"); params.append(user_id)
    if date_from.strip():
        clauses.append("t.created_at >= ?"); params.append(date_from.strip())
    if date_to.strip():
        clauses.append("t.created_at < ?"); params.append(date_to.strip() + "T23:59:59.999999+00:00")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    group_key = "COALESCE(t.batch_id, t.id)"
    grouped_select = f"""
        SELECT
            {group_key} AS group_id,
            MAX(t.id) AS id,
            MAX(t.user_id) AS user_id,
            COALESCE(NULLIF(MAX(t.batch_title), ''), MAX(t.title)) AS title,
            MAX(t.batch_title) AS batch_title,
            CASE
                WHEN SUM(CASE WHEN t.status = 'deleting' THEN 1 ELSE 0 END) > 0 THEN 'deleting'
                WHEN SUM(CASE WHEN t.status = 'paused' THEN 1 ELSE 0 END) > 0 THEN 'paused'
                WHEN SUM(CASE WHEN t.status = 'failed' THEN 1 ELSE 0 END) > 0 THEN 'failed'
                WHEN SUM(CASE WHEN t.status IN ('running', 'finalizing') THEN 1 ELSE 0 END) > 0 THEN 'running'
                WHEN SUM(CASE WHEN t.status = 'review' THEN 1 ELSE 0 END) > 0 THEN 'review'
                WHEN SUM(CASE WHEN t.status = 'queued' THEN 1 ELSE 0 END) > 0 THEN 'queued'
                ELSE 'done'
            END AS status,
            MAX(t.stage) AS stage,
            CAST(ROUND(AVG(COALESCE(t.progress_percent, 0))) AS INTEGER) AS progress_percent,
            SUM(COALESCE(t.estimated_minutes, 0)) AS estimated_minutes,
            SUM(COALESCE(t.credits_used, 0)) AS credits_used,
            SUM(COALESCE(t.credits_used, 0) * t.points_per_minute) AS points_used,
            MAX(t.error) AS error,
            MAX(t.created_at) AS created_at,
            MAX(t.updated_at) AS updated_at,
            CASE WHEN SUM(CASE WHEN t.completed_at IS NULL THEN 1 ELSE 0 END) = 0
                 THEN MAX(t.completed_at) END AS completed_at,
            MAX(t.batch_id) AS batch_id,
            MAX(t.batch_index) AS batch_index,
            MAX(t.batch_total) AS batch_total,
            COALESCE(MAX(u.email), MAX(t.user_id), '-') AS email,
            MAX(u.name) AS name,
            COUNT(*) AS task_count,
            SUM(CASE WHEN t.status = 'done' THEN 1 ELSE 0 END) AS done_count,
            SUM(CASE WHEN t.status = 'review' THEN 1 ELSE 0 END) AS review_count,
            SUM(CASE WHEN t.status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
            SUM(CASE WHEN t.status IN ('running', 'finalizing') THEN 1 ELSE 0 END) AS running_count,
            SUM(CASE WHEN t.status = 'queued' THEN 1 ELSE 0 END) AS queued_count,
            GROUP_CONCAT(CASE WHEN t.status = 'review' THEN t.id END) AS review_task_ids,
            GROUP_CONCAT(CASE WHEN t.status = 'done' THEN t.id END) AS done_task_ids,
            MAX(CASE WHEN t.status = 'failed' THEN t.id END) AS failed_task_id
        FROM tasks t
        LEFT JOIN users u ON u.id = t.user_id
        {where}
        GROUP BY {group_key}, t.user_id
    """
    with db() as connection:
        total = connection.execute(f"SELECT COUNT(*) AS count FROM ({grouped_select}) grouped", params).fetchone()["count"]
        rows = connection.execute(
            f"SELECT * FROM ({grouped_select}) grouped ORDER BY created_at DESC, group_id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        group_ids = [row["group_id"] for row in rows]
        usage_rows: dict[tuple[str, str | None], list[Any]] = {
            (row["group_id"], row["user_id"]): [] for row in rows
        }
        if group_ids:
            placeholders = ",".join("?" for _ in group_ids)
            all_usage_rows = connection.execute(
                f"""SELECT COALESCE(batch_id, id) AS group_id, user_id, id, status, stage, quality_json, provider,
                           model, input_tokens, output_tokens, total_tokens, api_cost_rmb
                    FROM tasks
                    WHERE COALESCE(batch_id, id) IN ({placeholders})""",
                group_ids,
            ).fetchall()
            for usage_row in all_usage_rows:
                group = (usage_row["group_id"], usage_row["user_id"])
                if group in usage_rows:
                    usage_rows[group].append(usage_row)
    grouped: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        review_ids = [value for value in str(item.pop("review_task_ids") or "").split(",") if value]
        done_ids = [value for value in str(item.pop("done_task_ids") or "").split(",") if value]
        failed_task_id = item.pop("failed_task_id")
        item.pop("group_id", None)
        if failed_task_id:
            item["id"] = failed_task_id
        item["review_task_ids"] = review_ids
        item["done_task_ids"] = done_ids
        if is_default_batch_title(item.get("batch_title")) and item.get("created_at"):
            item["batch_title"] = default_batch_title(item["created_at"])
            if not item.get("title") or is_default_batch_title(item.get("title")):
                item["title"] = item["batch_title"]
        item["points_used"] = round(float(item.get("points_used") or 0), 1)
        item["points_value_rmb"] = round(item["points_used"] / POINTS_PER_YUAN, 2)
        task_usage_rows = usage_rows[(row["group_id"], row["user_id"])]
        item["group_task_count"] = len(task_usage_rows)
        item["file_name"] = f"{item['group_task_count']} 集"
        item["paused_count"] = sum(task["status"] == "paused" for task in task_usage_rows)
        item["can_pause"] = any(task["status"] == "queued" for task in task_usage_rows)
        item["can_delete"] = not any(
            task["status"] in {"running", "deleting"} or
            task["stage"] == "uploading"
            for task in task_usage_rows
        )
        item["model_usage"] = _admin_model_usage(task_usage_rows)
        item["api_cost_rmb"] = round(sum(
            max(0.0, float(usage_row["api_cost_rmb"] or 0)) for usage_row in task_usage_rows
        ), 6)
        gross_profit = item["points_value_rmb"] - item["api_cost_rmb"]
        item["gross_profit_rmb"] = round(gross_profit, 4)
        item["gross_margin"] = round(gross_profit / item["points_value_rmb"], 4) if item["points_value_rmb"] > 0 else None
        lite_calls = int(item["model_usage"]["lite"]["calls"] or 0)
        turbo_calls = int(item["model_usage"]["turbo"]["calls"] or 0)
        item["model_mix_status"] = (
            "lite_dominant" if lite_calls > turbo_calls else
            "turbo_not_lower" if turbo_calls else "no_calls"
        )
        item["economics_status"] = (
            "loss" if gross_profit < 0 else
            "risk" if (
                item["gross_margin"] is not None and item["gross_margin"] < ARK_MIN_GROSS_MARGIN_RATIO
            ) or item["model_mix_status"] == "turbo_not_lower" else
            "healthy"
        )
        grouped.append(item)
    return {"items": grouped, "total": int(total), "limit": limit, "offset": offset}


def admin_control_task_group(request: Request, task_id: str, action: str) -> dict[str, Any]:
    """Apply queue controls to the full owner-scoped group behind the admin row."""
    admin = _require_admin(request)
    if action not in {"pause", "resume", "delete"}:
        raise HTTPException(status_code=404, detail="操作不存在")
    with db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        anchor = connection.execute("SELECT user_id, batch_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if anchor is None:
            if action == "delete":
                return {"status": "deleted", "count": 0}
            raise HTTPException(status_code=404, detail="任务不存在")
        scope = "user_id IS ? AND batch_id = ?" if anchor["batch_id"] else "user_id IS ? AND id = ?"
        scope_params = (anchor["user_id"], anchor["batch_id"] or task_id)
        rows = connection.execute(f"SELECT id, status, stage, progress_percent FROM tasks WHERE {scope}",
                                  scope_params).fetchall()
        stamp = now_iso()
        if action == "delete":
            if any(row["status"] == "running" or row["stage"] == "uploading" for row in rows):
                raise HTTPException(status_code=409, detail="仍有视频正在上传或识别，请暂停排队任务，等当前处理结束后再删除")
            changed = connection.execute(
                f"""UPDATE tasks SET status = 'deleting', stage = 'deleting', updated_at = ?
                    WHERE {scope} AND status != 'deleting'""",
                (stamp, *scope_params),
            ).rowcount
            status = "deleting"
        else:
            source, status = ("queued", "paused") if action == "pause" else ("paused", "queued")
            affected = [row for row in rows if row["status"] == source]
            changed = connection.execute(
                f"""UPDATE tasks SET status = ?, stage = CASE WHEN stage = 'uploading' THEN stage ELSE ? END,
                    updated_at = ? WHERE {scope} AND status = ?""",
                (status, status, stamp, *scope_params, source),
            ).rowcount
            if not changed and not any(row["status"] == status for row in rows):
                raise HTTPException(status_code=409, detail="该批次没有可以暂停或继续的排队任务")
            record_task_events(connection, [
                {"task_id": row["id"], "event_type": f"admin_task_{action}", "status": status,
                 "stage": "uploading" if status == "queued" and row["stage"] == "uploading" else status,
                 "progress_percent": row["progress_percent"], "message": "管理员已暂停" if action == "pause" else "管理员已恢复排队"}
                for row in affected
            ])
        if changed:
            connection.execute(
                "INSERT INTO admin_audit_logs(admin_user_id, action, target_type, target_id, detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (admin["id"], f"task_{action}", "batch" if anchor["batch_id"] else "task",
                 anchor["batch_id"] or task_id, f"episodes={changed}", stamp),
            )
    return {"status": status, "count": changed}


def admin_task_detail(request: Request, task_id: str) -> dict[str, Any]:
    """Return full task details and batch navigation to an administrator."""
    _require_admin(request)
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] == "deleting":
        raise HTTPException(status_code=409, detail="正在删除该任务")
    task["events"] = task_events(task_id)
    snapshot = pending_recheck_snapshot(task_id)
    task["recheck"] = {
        "pending": bool(snapshot),
        "snapshotCreatedAt": snapshot["created_at"] if snapshot else None,
    }
    with db() as connection:
        rows = connection.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND batch_id = ? ORDER BY batch_index, created_at, id",
            (task["user_id"], task["batchId"]),
        ).fetchall() if task.get("batchId") else []
    task["episodes"] = [row_to_task(row, include_result=False) for row in rows]
    return task


async def admin_approve_task(request: Request, task_id: str) -> dict[str, Any]:
    """Keep final screenplay approval with the task owner."""
    _require_admin(request)
    if not task_row(task_id):
        raise HTTPException(status_code=404, detail="任务不存在")
    raise HTTPException(status_code=409, detail="待复核剧本必须由所属用户自行确认，管理员不能代为通过")


async def admin_retry_task(request: Request, task_id: str, background: BackgroundTasks) -> dict[str, Any]:
    admin = _require_admin(request)
    row = task_row(task_id)
    user_id = str(row["user_id"]) if row else ""
    if not row:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not media_exists(row["stored_path"]):
        raise HTTPException(status_code=409, detail="原始视频不存在")
    task_status = str(row["status"] or "")
    if task_status not in {"failed", "review", "done"}:
        raise HTTPException(status_code=409, detail="只有失败、待复核或已完成任务可以重试")

    # Review retries and completed-task rechecks repair a result that was
    # already charged. They must not create a second credit-ledger entry; the
    # completed path also snapshots the delivered version first. Ordinary
    # failed-task retries retain the historical behavior and are charged again
    # after the original failure was refunded.
    retry_minutes = max(1, int(row["estimated_minutes"] or 1))
    pending_snapshot = pending_recheck_snapshot(task_id)
    free_recheck = task_status in {"review", "done"} or pending_snapshot is not None
    if free_recheck:
        with db() as connection:
            if task_status == "done":
                current = connection.execute("SELECT * FROM tasks WHERE id = ? AND status = 'done'", (task_id,)).fetchone()
                if not current:
                    raise HTTPException(status_code=409, detail="任务已被其他管理员处理")
                create_recheck_snapshot(connection, current)
            changed = connection.execute(
                """
                UPDATE tasks
                SET status = 'queued', stage = 'queued', progress_percent = 4,
                    error = NULL, result_json = NULL, delivery_json = NULL, quality_json = NULL, evidence_json = NULL, provider = NULL,
                    model = NULL, input_tokens = NULL, output_tokens = NULL, total_tokens = NULL,
                    api_cost_rmb = 0, attempts = 0, completed_at = NULL, updated_at = ?
                WHERE id = ? AND status = ?
                """,
                (now_iso(), task_id, task_status),
            ).rowcount
            if changed != 1:
                raise HTTPException(status_code=409, detail="任务已被其他管理员处理")
        event_type = "admin_done_recheck" if task_status == "done" else "admin_review_retry"
        message = "管理员发起已完成任务免费复核，原版本已保留" if task_status == "done" else "管理员退回复核问题，免费重新识别"
        record_task_event(task_id, event_type, message, status="queued", stage="queued", progress_percent=4)
        audit_action = "task_done_recheck" if task_status == "done" else "task_review_retry"
        _admin_audit(admin["id"], audit_action, "task", task_id, "quality recheck without additional user charge")
        return {
            "id": task_id,
            "status": "queued",
            "charged": False,
            "previousVersionPreserved": task_status == "done" or pending_snapshot is not None,
            "message": "已免费重新复核，原完成版本已保留" if task_status == "done" else "已退回复核并免费重新识别",
        }

    rate = language_rate(row["source_language"], row["output_language"], _get_user_by_id(user_id))
    with db() as connection:
        charged = _charge_user(connection, user_id, retry_minutes, rate)
        if charged is None:
            current = connection.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
            available = int(current["credits"] or 0) if current else 0
            raise HTTPException(status_code=402, detail=f"积分不足，当前剩余 {available} 积分")
        changed = connection.execute(
            """
            UPDATE tasks
            SET credits_used = ?, points_per_minute = ?, status = 'queued', stage = 'queued', progress_percent = 4,
                error = NULL, result_json = NULL, delivery_json = NULL, quality_json = NULL, evidence_json = NULL, provider = NULL,
                model = NULL, input_tokens = NULL, output_tokens = NULL, total_tokens = NULL,
                api_cost_rmb = 0, attempts = 0, completed_at = NULL, updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'failed'
            """,
            (retry_minutes, rate, now_iso(), task_id, user_id),
        ).rowcount
        if changed != 1:
            raise HTTPException(status_code=409, detail="任务已被其他请求重新排队")
        charge_points, balance = charged
        connection.execute(
            "INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, -charge_points, balance, "consume", "admin task retry", now_iso()),
        )
    record_task_event(task_id, "admin_retry", "管理员重新排队", status="queued", stage="queued", progress_percent=4)
    _admin_audit(admin["id"], "task_retry", "task", task_id)
    return {"id": task_id, "status": "queued", "charged": True}


async def admin_restore_task_recheck(request: Request, task_id: str) -> dict[str, Any]:
    """Restore the delivered version saved before a completed-task recheck."""
    admin = _require_admin(request)
    row = task_row(task_id)
    if not row:
        raise HTTPException(status_code=404, detail="任务不存在")
    if row["status"] not in {"review", "failed"}:
        raise HTTPException(status_code=409, detail="只有复核中或复核失败的任务可以恢复旧版本")
    if not restore_recheck_snapshot(task_id):
        raise HTTPException(status_code=409, detail="没有可恢复的已完成版本")
    record_task_event(
        task_id,
        "admin_recheck_restored",
        "管理员恢复上次已完成版本",
        status="done",
        stage="done",
        progress_percent=100,
    )
    _admin_audit(admin["id"], "task_recheck_restore", "task", task_id)
    return {"id": task_id, "status": "done", "message": "已恢复上次已完成版本"}


def admin_audit_logs(request: Request, limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    _require_admin(request)
    with db() as connection:
        total = connection.execute("SELECT COUNT(*) AS count FROM admin_audit_logs").fetchone()["count"]
        rows = connection.execute("SELECT a.*, u.email AS admin_email FROM admin_audit_logs a LEFT JOIN users u ON u.id=a.admin_user_id ORDER BY a.id DESC LIMIT ? OFFSET ?", (limit, offset)).fetchall()
    return {"items": [dict(row) for row in rows], "total": int(total), "limit": limit, "offset": offset}


# Task listing, detail, upload, and lifecycle actions
def list_tasks(request: Request, keyword: str = "", status: str = "all") -> list[dict[str, Any]]:
    user = current_user(request)
    clauses: list[str] = []
    params: list[Any] = [user["id"]]
    clauses.append("user_id = ?")
    clauses.append("status != 'deleting'")
    if keyword.strip():
        clauses.append("(title LIKE ? OR file_name LIKE ?)")
        value = f"%{keyword.strip()}%"
        params.extend([value, value])
    if status and status != "all":
        if status == "done":
            clauses.append("status IN ('done', 'review')")
        elif status == "running":
            clauses.append("status IN ('running', 'finalizing')")
        else:
            clauses.append("status = ?")
            params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    # The workspace only needs metadata.  Do not read/parse result_json here:
    # completed screenplays can be large, and their full payload is fetched by
    # the detail endpoint only when the user opens a task.
    list_columns = """
        id, title, file_name, duration_sec, estimated_minutes, credits_used, points_per_minute,
        status, stage, progress_percent, stage_progress_percent, error, created_at, updated_at,
        completed_at, batch_id, batch_title, batch_index, batch_total,
        source_language, output_language
    """
    with db() as connection:
        # The workspace is a recency-based task inbox: the most recently
        # created task must be visible first. Keep the id as a deterministic
        # tie-breaker for tasks created in the same timestamp tick.
        rows = connection.execute(f"SELECT {list_columns} FROM tasks {where} ORDER BY created_at DESC, id DESC", params).fetchall()
    return [user_task(row_to_task(row, include_result=False)) for row in rows]


def task_detail(request: Request, task_id: str) -> dict[str, Any]:
    task = get_task(task_id, current_user(request)["id"])
    if not task or task["status"] == "deleting":
        raise HTTPException(status_code=404, detail="任务不存在或已被删除")
    task["events"] = task_events(task_id)
    return user_task(task)


def _approve_user_tasks(user_id: str, task_ids: list[str]) -> dict[str, Any]:
    """Confirm owned drafts atomically, retaining findings and empty-body guards."""
    ids = list(dict.fromkeys(task_ids))
    approved_at = now_iso()
    changed_ids = []
    with db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        # One read per ID avoids SQLite's parameter limit on 999-episode batches.
        rows = [connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id),
        ).fetchone() for task_id in ids]
        if any(row is None for row in rows):
            raise HTTPException(status_code=404, detail="任务不存在或不属于当前账号")
        for row in rows:
            try:
                candidate = json.loads(row["result_json"] or "{}")
                quality = json.loads(row["quality_json"] or "{}")
            except (TypeError, ValueError):
                raise HTTPException(status_code=409, detail="剧本数据异常，请重新识别")
            if not isinstance(quality, dict) or not has_screenplay_body(candidate):
                raise HTTPException(status_code=409, detail=f"{row['title']}的剧本正文为空或异常，不能确认通过；本次未确认任何任务")
            if row["status"] == "done" and quality.get("deliveryStatus") == "approved":
                continue
            if row["status"] != "review":
                raise HTTPException(status_code=409, detail="只有待复核的剧本可以确认，请刷新任务状态")
            # Download acceptance does not clear unresolved automatic findings.
            automatic_passed = quality_gate(quality)[0]
            quality.update(automaticQualityStatus="passed" if automatic_passed else "review_required",
                           deliveryStatus="approved", approvedAt=approved_at,
                           approvedBy=user_id, approvalRole="user")
            if isinstance(quality.get("recheck"), dict):
                quality["recheck"]["adminApprovalRequired"] = False
                quality["recheck"]["userApprovalRequired"] = False
            connection.execute(
                """UPDATE tasks SET status = 'done', stage = 'done', progress_percent = 100,
                   completed_at = COALESCE(completed_at, ?), updated_at = ?, error = NULL,
                   quality_json = ? WHERE id = ? AND user_id = ? AND status = 'review'""",
                (approved_at, approved_at, json.dumps(quality, ensure_ascii=False), row["id"], user_id),
            )
            mark_recheck_resolved(connection, row["id"], "approved")
            changed_ids.append(row["id"])
        record_task_events(connection, [dict(task_id=task_id, event_type="user_approved",
            message="用户自行复核确认，剧本可以下载", status="done", stage="done", progress_percent=100)
            for task_id in changed_ids])
    return {"ids": ids, "status": "done", "approvedCount": len(changed_ids),
            "alreadyApprovedCount": len(ids) - len(changed_ids), "message": "复核完成，可以下载"}


async def approve_task(request: Request, task_id: str) -> dict[str, Any]:
    return _approve_user_tasks(current_user(request)["id"], [task_id])


async def approve_tasks_batch(request: Request) -> dict[str, Any]:
    user = current_user(request)
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="复核参数不是合法 JSON")
    ids = payload.get("taskIds") if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not 1 <= len(ids) <= 999 or any(
        not isinstance(task_id, str) or not task_id.strip() or len(task_id) > 200 for task_id in ids
    ):
        raise HTTPException(status_code=400, detail="请提交 1 至 999 个待复核任务")
    return _approve_user_tasks(user["id"], ids)


def task_event_list(request: Request, task_id: str, limit: int = Query(100, ge=1, le=200)) -> list[dict[str, Any]]:
    if not task_row(task_id, current_user(request)["id"]):
        raise HTTPException(status_code=404, detail="任务不存在或已被删除")
    return user_events(task_events(task_id, limit))


async def create_upload_batch(request: Request) -> dict[str, Any]:
    """Reserve one batch and return independent per-episode upload targets."""
    user = current_user(request)
    try:
        payload = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="上传批次参数不是合法 JSON") from exc
    raw_files = payload.get("files") if isinstance(payload, dict) else None
    title = str(payload.get("title") or "").strip() if isinstance(payload, dict) else ""
    source_language, output_language = _required_languages(
        payload.get("sourceLanguage") if isinstance(payload, dict) else None,
        payload.get("outputLanguage") if isinstance(payload, dict) else None,
    )
    if not isinstance(raw_files, list) or not raw_files or len(raw_files) > 999:
        raise HTTPException(status_code=400, detail="一次最多上传 999 个视频")

    prepared: list[dict[str, Any]] = []
    for input_index, raw in enumerate(raw_files):
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="视频参数不完整")
        name = safe_filename(str(raw.get("name") or "video.mp4"))
        if not name.lower().endswith(".mp4"):
            raise HTTPException(status_code=400, detail=f"{name} 不是 MP4 视频")
        try:
            size = int(raw.get("size") or 0)
            duration = float(raw.get("durationSec") or 0)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f"{name} 的大小或时长无效") from exc
        if size <= 0 or size > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"{name} 超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 或为空")
        if duration <= 0 or duration > MAX_DURATION_SECONDS:
            raise HTTPException(status_code=400, detail=f"{name} 时长必须不超过 {MAX_DURATION_MINUTES} 分钟")
        task_id = f"task-{uuid.uuid4().hex}"
        stored_path = object_uri(task_id) if object_storage_enabled() else str(local_upload_path(task_id))
        prepared.append({
            "id": task_id,
            "name": name,
            "size": size,
            "duration": duration,
            "minutes": max(1, math.ceil(duration / 60)),
            "input_index": input_index,
            "stored_path": stored_path,
            "source_language": source_language,
            "output_language": output_language,
        })

    total_duration = sum(float(item["duration"]) for item in prepared)
    total_minutes = max(1, math.ceil(total_duration / 60))
    _allocate_batch_billing_minutes(prepared, total_minutes)
    rate = language_rate(source_language, output_language, user)
    total_points = total_minutes * rate
    if total_points > int(user["credits"]):
        raise HTTPException(status_code=402, detail=f"积分不足，预计需要 {total_points:.1f} 积分")
    with db() as connection:
        queue = _queue_summary(connection, sum(item["minutes"] for item in prepared))
    if queue["blocked"]:
        raise HTTPException(status_code=429, detail=f"当前任务排队预计超过 {QUEUE_MAX_WAIT_MINUTES // 60} 小时，请稍后再上传", headers={"Retry-After": "600"})

    # Validate object-storage signing before charging the account.  Local
    # targets use an authenticated same-origin PUT instead.
    for item in prepared:
        item["upload"] = (
            presigned_put(item["stored_path"], "video/mp4")
            if is_object_uri(item["stored_path"])
            else {
                "url": f"/api/uploads/{item['id']}",
                "method": "PUT",
                "headers": {"Content-Type": "video/mp4"},
                "mode": "local",
            }
        )

    created = now_iso()
    batch_id = f"batch-{uuid.uuid4().hex}"
    batch_title = title or default_batch_title(created)
    prepared.sort(key=lambda item: episode_sort_key(item["name"], int(item["input_index"])))
    with db() as connection:
        charged = _charge_user(connection, user["id"], total_minutes, rate)
        if charged is None:
            raise HTTPException(status_code=402, detail="积分不足，请刷新后重试")
        for index, item in enumerate(prepared, start=1):
            connection.execute(
                """INSERT INTO tasks
                (id, user_id, title, file_name, stored_path, file_size, mime_type, duration_sec,
                 estimated_minutes, credits_used, points_per_minute, source_language, output_language, status, stage, progress_percent, created_at, updated_at,
                 batch_id, batch_title, batch_index, batch_total)
                VALUES (?, ?, ?, ?, ?, ?, 'video/mp4', ?, ?, ?, ?, ?, ?, 'queued', 'uploading', 1, ?, ?, ?, ?, ?, ?)""",
                (
                    item["id"], user["id"], title_with_episode(title or title_from_filename(item["name"]), item["name"]),
                    item["name"], item["stored_path"], item["size"], item["duration"], item["minutes"],
                    item["billing_minutes"], rate, item["source_language"], item["output_language"], created, created,
                    batch_id, batch_title, index, len(prepared),
                ),
            )
        # Initial upload reservations and their first timeline event share the
        # same transaction.  This avoids opening/committing one SQLite
        # connection per episode for a 100+ episode batch.
        record_task_events(connection, [
            {
                "task_id": item["id"],
                "event_type": "uploading",
                "message": "等待视频上传",
                "status": "queued",
                "stage": "uploading",
                "progress_percent": 1,
            }
            for item in prepared
        ])
        charge_points, balance = charged
        connection.execute(
            "INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user["id"], -charge_points, balance, "consume", "视频识别消费", created),
        )
    uploads = []
    for item in prepared:
        uploads.append({
            "taskId": item["id"],
            "inputIndex": item["input_index"],
            "fileName": item["name"],
            **item["upload"],
            "completeUrl": f"/api/uploads/{item['id']}/complete" if item["upload"]["mode"] == "object" else None,
            "abortUrl": f"/api/uploads/{item['id']}/abort",
        })
    return {"batchId": batch_id, "uploads": uploads, "count": len(uploads), "storage": "object" if object_storage_enabled() else "local"}


async def upload_task_media(request: Request, task_id: str) -> dict[str, Any]:
    """Accept one raw MP4; independent requests allow bounded parallel upload."""
    user_id = current_user(request)["id"]
    row = task_row(task_id, user_id)
    if not row:
        raise HTTPException(status_code=404, detail="上传任务不存在")
    if _upload_already_accepted(row):
        # A lost PUT response can be retried after a worker has already
        # claimed/completed this episode. Never overwrite its source again.
        return {"taskId": task_id, "status": row["status"]}
    if row["status"] not in {"queued", "paused"} or row["stage"] != "uploading" or is_object_uri(row["stored_path"]):
        raise HTTPException(status_code=409, detail="该任务当前不能上传")
    expected_size = int(row["file_size"] or 0)
    content_length = request.headers.get("content-length")
    if content_length and int(content_length) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="文件过大")
    target = Path(row["stored_path"])
    temporary = target.with_suffix(f".{uuid.uuid4().hex}.part")
    size = 0
    try:
        with temporary.open("wb") as output:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="文件过大")
                output.write(chunk)
        if size <= 0 or (expected_size and size != expected_size):
            raise HTTPException(status_code=400, detail="上传文件不完整，请重试")
        duration = await asyncio.to_thread(probe_duration, temporary)
        if duration and duration > MAX_DURATION_SECONDS:
            raise HTTPException(status_code=400, detail=f"视频超过 {MAX_DURATION_MINUTES} 分钟")
        with db() as connection:
            status = finish_task_upload(connection, task_id, local_files=(temporary, target),
                                        media=(size, duration or float(row["duration_sec"] or 0)))
            if status is None:
                raise HTTPException(status_code=409, detail="上传任务已取消或状态已变化")
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {"taskId": task_id, "status": status}


def _upload_already_accepted(row: sqlite3.Row | dict[str, Any]) -> bool:
    return row["stage"] != "uploading" and row["status"] in {"queued", "paused", "running", "finalizing", "done", "review"}


async def complete_task_upload(request: Request, task_id: str) -> dict[str, Any]:
    """Confirm that a browser direct-to-object-store PUT is complete."""
    user_id = current_user(request)["id"]
    row = task_row(task_id, user_id)
    if not row:
        raise HTTPException(status_code=404, detail="上传任务不存在")
    if _upload_already_accepted(row):
        return {"taskId": task_id, "status": row["status"]}
    if row["status"] not in {"queued", "paused"} or row["stage"] != "uploading" or not is_object_uri(row["stored_path"]):
        raise HTTPException(status_code=409, detail="该任务当前不能确认上传")
    info = await asyncio.to_thread(media_info, row["stored_path"])
    expected_size = int(row["file_size"] or 0)
    if not info or int(info.get("size") or 0) != expected_size:
        raise HTTPException(status_code=409, detail="对象存储中的文件尚未完整上传", headers={"Retry-After": "1"})
    # A HEAD request can overlap an abort/expiry or a second confirmation.
    # Only the still-uploading reservation may transition into the queue.
    with db() as connection:
        status = finish_task_upload(connection, task_id)
    if status is None:
        current = task_row(task_id, user_id)
        if current and _upload_already_accepted(current):
            return {"taskId": task_id, "status": current["status"]}
        raise HTTPException(status_code=409, detail="上传任务已取消或状态已变化")
    return {"taskId": task_id, "status": status}


async def abort_task_upload(request: Request, task_id: str) -> dict[str, Any]:
    """Cancel an incomplete upload and return its allocated points once."""
    user_id = current_user(request)["id"]
    row = task_row(task_id, user_id)
    if not row:
        raise HTTPException(status_code=404, detail="上传任务不存在")
    if row["status"] not in {"queued", "paused"} or row["stage"] != "uploading":
        raise HTTPException(status_code=409, detail="只有未完成上传可以取消")
    completed = now_iso()
    with db() as connection:
        claimed = connection.execute(
            "UPDATE tasks SET status = 'failed', stage = 'failed', progress_percent = 100, error = ?, completed_at = ?, updated_at = ? WHERE id = ? AND user_id = ? AND status IN ('queued', 'paused') AND stage = 'uploading'",
            ("视频上传未完成，已退回本集积分", completed, completed, task_id, user_id),
        ).rowcount
        if claimed != 1:
            raise HTTPException(status_code=409, detail="上传状态已变化")
        _refund_task_once(task_id, user_id, int(row["credits_used"] or 0), connection=connection)
        record_task_events(connection, [dict(task_id=task_id, event_type="upload_aborted",
            message="视频上传失败，已退回本集积分", status="failed", stage="failed", progress_percent=100)])
    try:
        await asyncio.to_thread(delete_media, row["stored_path"])
    except Exception:
        logger.warning("upload_abort_delete_failed task_id=%s", task_id)
    return {"taskId": task_id, "status": "failed"}


async def create_task(
    request: Request,
    background: BackgroundTasks,
    file: UploadFile = File(...),
    title: str = Form(""),
    durationSec: float = Form(0),
    sourceLanguage: str = Form(""),
    outputLanguage: str = Form(""),
) -> dict[str, Any]:
    user = current_user(request)
    source_language, output_language = _required_languages(sourceLanguage, outputLanguage)
    file_name = safe_filename(file.filename or "video.mp4")
    if not file_name.lower().endswith(".mp4"):
        raise HTTPException(status_code=400, detail="目前只支持 MP4 视频")
    task_id = f"task-{uuid.uuid4().hex}"
    target = UPLOAD_DIR / f"{task_id}.mp4"
    size = 0
    try:
        with target.open("wb") as output:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="文件超过 500 MB")
                output.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    duration = probe_duration(target) or max(0, float(durationSec or 0))
    if duration > MAX_DURATION_SECONDS:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=f"视频超过 {MAX_DURATION_MINUTES} 分钟")
    created = now_iso()
    task_title = title_with_episode(title.strip() or title_from_filename(file_name), file_name)
    estimated = max(1, math.ceil(duration / 60)) if duration else 1
    rate = language_rate(source_language, output_language, user)
    with db() as connection:
        connection.execute(
            """
            INSERT INTO tasks
              (id, user_id, title, file_name, stored_path, file_size, mime_type, duration_sec,
               estimated_minutes, credits_used, points_per_minute, source_language, output_language, status, stage, progress_percent,
               created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', 4, ?, ?)
            """,
            (
                task_id,
                user["id"],
                task_title,
                file_name,
                str(target),
                size,
                file.content_type or mimetypes.guess_type(file_name)[0] or "video/mp4",
                duration,
                estimated,
                estimated,
                rate,
                source_language,
                output_language,
                created,
                created,
            ),
        )
        charged = _charge_user(connection, user["id"], estimated, rate)
        if charged is None:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=402, detail=f"积分不足，当前剩余 {user['credits']} 积分")
        charge_points, balance_after = charged
        connection.execute("UPDATE users SET credits = ? WHERE id = ?", (balance_after, user["id"]))
        connection.execute("INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)", (user["id"], -charge_points, balance_after, "consume", "视频识别消耗", created))
    record_task_event(task_id, "created", "任务已创建", status="queued", stage="queued", progress_percent=4)
    logger.info(
        "task_created task_id=%s title=%s file=%s size_bytes=%s request_id=%s",
        task_id,
        task_title,
        file_name,
        size,
        REQUEST_ID.get(),
    )
    return user_task(get_task(task_id, user["id"]))  # type: ignore[arg-type]


async def create_tasks_batch(
    request: Request,
    files: list[UploadFile] = File(...),
    title: str = Form(""),
    sourceLanguage: str = Form(""),
    outputLanguage: str = Form(""),
) -> dict[str, Any]:
    """Persist up to 999 independent MP4 jobs for the durable worker queue."""
    user = current_user(request)
    source_language, output_language = _required_languages(sourceLanguage, outputLanguage)
    if not files or len(files) > 999:
        raise HTTPException(status_code=400, detail="一次最多上传 999 个视频")
    prepared: list[dict[str, Any]] = []
    try:
        for upload in files:
            name = safe_filename(upload.filename or "video.mp4")
            if not name.lower().endswith(".mp4"):
                raise HTTPException(status_code=400, detail="目前只支持 MP4 视频")
            task_id = f"task-{uuid.uuid4().hex}"
            target = UPLOAD_DIR / f"{task_id}.mp4"
            size = 0
            with target.open("wb") as output:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_UPLOAD_BYTES:
                        raise HTTPException(status_code=413, detail=f"{name} 超过 500 MB")
                    output.write(chunk)
            duration = probe_duration(target) or 0
            if duration <= 0 or duration > MAX_DURATION_SECONDS:
                raise HTTPException(status_code=400, detail=f"{name} 时长必须不超过 {MAX_DURATION_MINUTES} 分钟")
            minutes = max(1, int((duration + 59) // 60))
            prepared.append({"id": task_id, "name": name, "target": target, "size": size, "duration": duration, "minutes": minutes, "input_index": len(prepared)})
    except Exception:
        for item in prepared:
            item["target"].unlink(missing_ok=True)
        raise
    # Bill the aggregate duration once.  Rounding every episode separately
    # turns a 51:16 batch into 83 billable minutes instead of 52.
    total_duration = sum(float(item["duration"] or 0) for item in prepared)
    total_minutes = max(1, math.ceil(total_duration / 60))
    _allocate_batch_billing_minutes(prepared, total_minutes)
    rate = language_rate(source_language, output_language, user)
    total_points = total_minutes * rate
    if total_points > int(user["credits"]):
        for item in prepared:
            item["target"].unlink(missing_ok=True)
        raise HTTPException(status_code=402, detail=f"积分不足，预计需要 {total_points:.1f} 积分")
    with db() as connection:
        queue = _queue_summary(connection, sum(item["minutes"] for item in prepared))
    if queue["blocked"]:
        for item in prepared:
            item["target"].unlink(missing_ok=True)
        raise HTTPException(status_code=429, detail=f"当前任务排队预计超过 {QUEUE_MAX_WAIT_MINUTES // 60} 小时，请稍后再上传", headers={"Retry-After": "600"})
    created = now_iso()
    batch_id = f"batch-{uuid.uuid4().hex}"
    batch_title = title.strip() or default_batch_title(created)
    prepared.sort(key=lambda item: episode_sort_key(item["name"], int(item.get("input_index") or 0)))
    with db() as connection:
        charged = _charge_user(connection, user["id"], total_minutes, rate)
        if charged is None:
            for item in prepared:
                item["target"].unlink(missing_ok=True)
            current = connection.execute("SELECT credits FROM users WHERE id = ?", (user["id"],)).fetchone()
            available = int(current["credits"] or 0) if current else 0
            raise HTTPException(status_code=402, detail=f"积分不足，当前剩余 {available} 积分")
        for index, item in enumerate(prepared, start=1):
            connection.execute("INSERT INTO tasks (id, user_id, title, file_name, stored_path, file_size, mime_type, duration_sec, estimated_minutes, credits_used, points_per_minute, source_language, output_language, status, stage, progress_percent, created_at, updated_at, batch_id, batch_title, batch_index, batch_total) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'queued', 4, ?, ?, ?, ?, ?, ?)", (item["id"], user["id"], title_with_episode(title.strip() or title_from_filename(item["name"]), item["name"]), item["name"], str(item["target"]), item["size"], "video/mp4", item["duration"], item["minutes"], item["billing_minutes"], rate, source_language, output_language, created, created, batch_id, batch_title, index, len(prepared)))
        _, balance = charged
        connection.execute("UPDATE users SET credits = ? WHERE id = ?", (balance, user["id"]))
        connection.execute("INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)", (user["id"], -total_points, balance, "consume", "视频识别消费", created))
    result = []
    for item in prepared:
        record_task_event(item["id"], "created", "任务已进入队列", status="queued", stage="queued", progress_percent=4)
        result.append(user_task(get_task(item["id"], user["id"])))
    return {"tasks": result, "count": len(result)}


async def retry_task(request: Request, task_id: str, background: BackgroundTasks) -> dict[str, Any]:
    user_id = current_user(request)["id"]
    row = task_row(task_id, user_id)
    if row and row["status"] != "failed":
        raise HTTPException(status_code=409, detail="只有失败任务可以重试")
    if not row:
        raise HTTPException(status_code=404, detail="任务不存在")
    if not media_exists(row["stored_path"]):
        raise HTTPException(status_code=409, detail="原始视频已不存在，无法重试")
    retry_minutes = max(1, int(row["estimated_minutes"] or 1))
    rate = language_rate(row["source_language"], row["output_language"], _get_user_by_id(user_id))
    with db() as connection:
        charged = _charge_user(connection, user_id, retry_minutes, rate)
        if charged is None:
            current = connection.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
            available = int(current["credits"] or 0) if current else 0
            raise HTTPException(status_code=402, detail=f"积分不足，当前剩余 {available} 积分")
        changed = connection.execute(
            """
            UPDATE tasks
            SET credits_used = ?, points_per_minute = ?, status = 'queued', stage = 'queued', progress_percent = 4,
                error = NULL, result_json = NULL, delivery_json = NULL, quality_json = NULL, evidence_json = NULL, provider = NULL,
                model = NULL, input_tokens = NULL, output_tokens = NULL, total_tokens = NULL,
                api_cost_rmb = 0, attempts = 0, completed_at = NULL, updated_at = ?
            WHERE id = ? AND user_id = ? AND status = 'failed'
            """,
            (retry_minutes, rate, now_iso(), task_id, user_id),
        ).rowcount
        if changed != 1:
            raise HTTPException(status_code=409, detail="任务已被其他请求重新排队")
        charge_points, balance = charged
        connection.execute(
            "INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, -charge_points, balance, "consume", "failed task retry", now_iso()),
        )
    record_task_event(task_id, "retry", "任务已重新排队", status="queued", stage="queued", progress_percent=4)
    logger.info("task_retry task_id=%s request_id=%s", task_id, REQUEST_ID.get())
    return user_task(get_task(task_id, user_id))  # type: ignore[arg-type]


def delete_task(request: Request, task_id: str) -> Response:
    row = task_row(task_id, current_user(request)["id"])
    if not row:
        return Response(status_code=204)
    if row["status"] == "deleting":
        return Response(status_code=204)
    try:
        delete_media(row["stored_path"])
    except Exception as exc:
        logger.warning("task_media_delete_failed task_id=%s error=%s", task_id, safe_error_text(exc))
    with db() as connection:
        connection.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        connection.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
        connection.execute("DELETE FROM task_recheck_snapshots WHERE task_id = ?", (task_id,))
    logger.info("task_deleted task_id=%s request_id=%s", task_id, REQUEST_ID.get())
    return Response(status_code=204)


def _download_markdown(task: dict[str, Any]) -> str:
    if not has_screenplay_body(task.get("result")):
        raise HTTPException(status_code=409, detail=f"{task.get('title') or '该任务'}的剧本正文为空，请重新识别；本次未生成下载文件")
    return script_to_markdown(task)


def download_all_tasks(request: Request, fmt: str = Query("md", pattern="^(md|txt)$")) -> Response:
    user = current_user(request)
    with db() as connection:
        rows = connection.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND status IN ('done', 'review') ORDER BY created_at ASC",
            (user["id"],),
        ).fetchall()
    if not rows:
        raise HTTPException(status_code=409, detail="暂无已完成剧本")
    rows = [
        row
        for _, row in sorted(
            enumerate(rows),
            key=lambda pair: episode_sort_key(str(pair[1]["file_name"] or ""), pair[0]),
        )
    ]
    content_parts = []
    for row in rows:
        task = row_to_task(row)
        markdown = _download_markdown(task)
        content_parts.append(markdown if fmt == "md" else re.sub(r"^#{1,6}\\s+", "", markdown, flags=re.MULTILINE))
    content = "\n\n---\n\n".join(content_parts)
    filename = f"全部剧本.{fmt}"
    encoded_filename = quote(filename)
    return Response(content=content, media_type="text/markdown" if fmt == "md" else "text/plain", headers={"X-Filename": encoded_filename, "Content-Disposition": f"attachment; filename=all-scripts.{fmt}; filename*=UTF-8''{encoded_filename}"})


def download_batch(request: Request, batch_id: str, fmt: str = Query("md", pattern="^(md|txt)$")) -> Response:
    user = current_user(request)
    with db() as connection:
        rows = connection.execute(
            "SELECT * FROM tasks WHERE user_id = ? AND batch_id = ? AND status IN ('done', 'review') ORDER BY created_at ASC",
            (user["id"], batch_id),
        ).fetchall()
    if not rows:
        raise HTTPException(status_code=409, detail="该批次暂无可下载的剧本")
    rows = sorted(rows, key=lambda row: episode_sort_key(str(row["file_name"] or ""), int(row["batch_index"] or 0)))
    parts = []
    for row in rows:
        markdown = _download_markdown(row_to_task(row))
        parts.append(markdown if fmt == "md" else re.sub(r"^#{1,6}\s+", "", markdown, flags=re.MULTILINE))
    content = "\n\n---\n\n".join(parts)
    raw_title = rows[0]["batch_title"]
    title = safe_filename(
        default_batch_title(rows[0]["created_at"])
        if is_default_batch_title(raw_title)
        else (raw_title or "批次剧本")
    )
    encoded_filename = quote(f"{title}.{fmt}")
    return Response(content=content, media_type="text/markdown" if fmt == "md" else "text/plain", headers={"X-Filename": encoded_filename, "Content-Disposition": f"attachment; filename=batch-scripts.{fmt}; filename*=UTF-8''{encoded_filename}"})


def download_task(request: Request, task_id: str, fmt: str = Query("md", pattern="^(md|txt)$")) -> Response:
    task = get_task(task_id, current_user(request)["id"])
    if not task or task["status"] not in {"done", "review"} or not task.get("result"):
        raise HTTPException(status_code=409, detail="剧本还不能下载")
    markdown = _download_markdown(task)
    content = markdown if fmt == "md" else re.sub(r"^#{1,6}\s+", "", markdown, flags=re.MULTILINE)
    filename = f"{safe_filename(task['title'])}.{fmt}"
    encoded_filename = quote(filename)
    return Response(
        content=content,
        media_type="text/markdown" if fmt == "md" else "text/plain",
        headers={
            "X-Filename": encoded_filename,
            "Content-Disposition": f"attachment; filename=script.{fmt}; filename*=UTF-8''{encoded_filename}",
        },
    )
