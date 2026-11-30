"""Application entrypoint.

The web service is intentionally assembled here in one place.  Domain code is
kept in small modules so a page/API area can be found without reading the
entire backend file, while route paths and middleware remain easy to audit.
"""

from __future__ import annotations

import asyncio
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from .adaptation_routes import (
    ENABLED as ADAPTATION_ENABLED,
    admin_adaptations,
    admin_user_detail,
    init_adaptations,
    router as adaptation_router,
)
from .creation_routes import init_creations, router as creation_router
from .auth_store import init_db
from .config import CORS_ORIGINS, FRONTEND_DIR
from .middleware import RateLimitMiddleware, RequestLogMiddleware
from .routes import (
    admin_audit_logs,
    admin_overview,
    admin_approve_task,
    admin_control_task_group,
    admin_restore_task_recheck,
    admin_task_detail,
    admin_recharge_ledger,
    admin_retry_task,
    admin_tasks,
    admin_user_credits,
    admin_user_ledger,
    admin_user_status,
    admin_users,
    approve_task,
    approve_tasks_batch,
    create_task,
    create_tasks_batch,
    create_upload_batch,
    upload_task_media,
    complete_task_upload,
    abort_task_upload,
    delete_task,
    download_task,
    download_all_tasks,
    download_batch,
    health,
    list_tasks,
    login,
    logout,
    metrics,
    profile,
    queue_summary,
    register,
    request_auth_code,
    reset_password,
    retry_task,
    task_detail,
    task_event_list,
    user_credit_ledger,
)
from .worker import run_worker

worker_task: asyncio.Task | None = None


# ---------------------------------------------------------------------------
# FastAPI application and cross-cutting middleware
# ---------------------------------------------------------------------------

app = FastAPI(title="剧编编 API", version="0.1.0")
app.add_middleware(
    CORSMiddleware,
    # Credentials are carried by the session cookie, so wildcard origins are
    # unsafe and are rejected inconsistently by browsers. Keep cross-origin
    # access limited to the configured first-party frontends.
    allow_origins=list(CORS_ORIGINS),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Accept", "Content-Type", "X-Request-ID"],
)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(RequestLogMiddleware)


@app.middleware("http")
async def no_cache_frontend(request, call_next):
    """Prevent stale HTML/assets from resurrecting an older workspace UI."""
    response = await call_next(request)
    path = request.url.path
    if path in {"/", "/index.html"} or path.startswith(("/js/", "/css/")):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    return response


# ---------------------------------------------------------------------------
# API route table (the handlers themselves live in routes.py)
# ---------------------------------------------------------------------------

app.add_api_route("/api/health", health, methods=["GET"])
app.add_api_route("/api/metrics", metrics, methods=["GET"])
app.add_api_route("/api/auth/request-code", request_auth_code, methods=["POST"])
app.add_api_route("/api/auth/register", register, methods=["POST"])
app.add_api_route("/api/auth/login", login, methods=["POST"])
app.add_api_route("/api/auth/reset-password", reset_password, methods=["POST"])
app.add_api_route("/api/auth/logout", logout, methods=["POST"])
app.add_api_route("/api/me", profile, methods=["GET"])
app.add_api_route("/api/me/ledger", user_credit_ledger, methods=["GET"])
app.add_api_route("/api/queue/summary", queue_summary, methods=["GET"])
app.add_api_route("/api/admin/overview", admin_overview, methods=["GET"])
app.add_api_route("/api/admin/users", admin_users, methods=["GET"])
app.add_api_route("/api/admin/users/{user_id}/status", admin_user_status, methods=["PATCH"])
app.add_api_route("/api/admin/users/{user_id}/credits", admin_user_credits, methods=["POST"])
app.add_api_route("/api/admin/recharges", admin_recharge_ledger, methods=["GET"])
app.add_api_route("/api/admin/users/{user_id}/ledger", admin_user_ledger, methods=["GET"])
app.add_api_route("/api/admin/tasks", admin_tasks, methods=["GET"])
app.add_api_route("/api/admin/tasks/{task_id}", admin_task_detail, methods=["GET"])
app.add_api_route("/api/admin/tasks/{task_id}/approve", admin_approve_task, methods=["POST"])
app.add_api_route("/api/admin/tasks/{task_id}/retry", admin_retry_task, methods=["POST"])
app.add_api_route("/api/admin/tasks/{task_id}/restore-recheck", admin_restore_task_recheck, methods=["POST"])
app.add_api_route("/api/admin/task-groups/{task_id}/{action}", admin_control_task_group, methods=["POST"])
app.add_api_route("/api/admin/audit-logs", admin_audit_logs, methods=["GET"])
app.add_api_route("/api/tasks", list_tasks, methods=["GET"])
app.add_api_route("/api/tasks/approve-batch", approve_tasks_batch, methods=["POST"])
app.add_api_route("/api/tasks/{task_id}/approve", approve_task, methods=["POST"])
app.add_api_route("/api/tasks/{task_id}", task_detail, methods=["GET"])
app.add_api_route("/api/tasks/{task_id}/events", task_event_list, methods=["GET"])
app.add_api_route("/api/tasks", create_task, methods=["POST"])
app.add_api_route("/api/tasks/batch", create_tasks_batch, methods=["POST"])
app.add_api_route("/api/uploads/batch", create_upload_batch, methods=["POST"])
app.add_api_route("/api/uploads/{task_id}", upload_task_media, methods=["PUT"])
app.add_api_route("/api/uploads/{task_id}/complete", complete_task_upload, methods=["POST"])
app.add_api_route("/api/uploads/{task_id}/abort", abort_task_upload, methods=["POST"])
app.add_api_route("/api/tasks/{task_id}/retry", retry_task, methods=["POST"])
app.add_api_route("/api/tasks/{task_id}", delete_task, methods=["DELETE"], status_code=204)
app.add_api_route("/api/tasks/{task_id}/download", download_task, methods=["GET"])
app.add_api_route("/api/export/tasks-all", download_all_tasks, methods=["GET"])
app.add_api_route("/api/export/batch/{batch_id}", download_batch, methods=["GET"])


# Create tables before the first request, matching the original startup order.
init_db()
if ADAPTATION_ENABLED:
    init_adaptations()
    app.include_router(adaptation_router)
    app.add_api_route("/api/admin/adaptations", admin_adaptations, methods=["GET"])
    app.add_api_route("/api/admin/users/{user_id}", admin_user_detail, methods=["GET"])
init_creations()
app.include_router(creation_router)

@app.on_event("startup")
async def start_durable_worker() -> None:
    global worker_task
    worker_task = asyncio.create_task(run_worker())

@app.on_event("shutdown")
async def stop_durable_worker() -> None:
    if worker_task:
        worker_task.cancel()


# The frontend is served last so API routes always win over static fallback.
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
