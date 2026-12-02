"""Leased, optimistic batch identity publication; provider calls hold no DB lock."""
from __future__ import annotations

import json
import time
import uuid

from .batch_identity import VERSION, IdentityPlanError, apply_plan, build_request, fingerprint
from .logging_setup import logger, safe_error_text


def _decode(value, default):
    try:
        return json.loads(value) if value else default
    except (ValueError, TypeError):
        return default


def _rows(connection, batch_id):
    return [dict(r) for r in connection.execute(
        """SELECT id,status,result_json,delivery_json,quality_json,evidence_json,output_language
        FROM tasks WHERE batch_id=? AND result_json IS NOT NULL
        AND status IN ('done','review','finalizing')
        ORDER BY COALESCE(batch_index,2147483647),created_at,id""", (batch_id,))]


def reconcile(batch_id, db, record_events, now_iso):
    """Return None for legacy/offline paths; otherwise own this finalization.

    A persisted source snapshot and lease prevent repeated calls by concurrent
    workers. A changed/retried task invalidates publication by exact fingerprint.
    Failed or ambiguous plans still publish the preserved draft with explicit
    findings, consistent with the product's existing download policy.
    """
    from .config import ARK_API_KEYS, VIDEO_PROVIDER
    if VIDEO_PROVIDER != "ark" or not ARK_API_KEYS:
        return None
    from .providers import ark_batch_identity_plan
    token = uuid.uuid4().hex
    with db() as connection:
        waiting = connection.execute("SELECT 1 FROM tasks WHERE batch_id=? AND status='finalizing' LIMIT 1", (batch_id,)).fetchone()
        if not waiting:
            return 0
        connection.execute("""CREATE TABLE IF NOT EXISTS batch_identity_runs (
            batch_id TEXT NOT NULL, fingerprint TEXT NOT NULL, version TEXT NOT NULL,
            status TEXT NOT NULL, owner TEXT, lease_until REAL, originals_json TEXT NOT NULL,
            plan_json TEXT, audit_json TEXT, usage_json TEXT, error TEXT,
            PRIMARY KEY(batch_id,fingerprint,version))""")
        # No network or parsing of large result objects while holding this lock.
        connection.execute("BEGIN IMMEDIATE") if not connection.in_transaction else None
        if connection.execute("""SELECT 1 FROM tasks WHERE batch_id=?
                AND status NOT IN ('done','review','failed','finalizing') LIMIT 1""", (batch_id,)).fetchone():
            return 0
        rows = _rows(connection, batch_id)
        if not rows:
            return 0
        source_key = fingerprint(rows)
        prior = connection.execute("SELECT * FROM batch_identity_runs WHERE batch_id=? AND fingerprint=? AND version=?",
                                   (batch_id, source_key, VERSION)).fetchone()
        if prior and prior["status"] == "running" and prior["lease_until"] > time.time():
            return 0
        # A stored plan can be reapplied without charging again after an
        # interruption between receiving the response and publishing tasks.
        cached = _decode(prior["plan_json"], None) if prior else None
        usage = _decode(prior["usage_json"], {}) if prior else {}
        connection.execute("""INSERT INTO batch_identity_runs
            (batch_id,fingerprint,version,status,owner,lease_until,originals_json)
            VALUES(?,?,?,'running',?,?,?) ON CONFLICT(batch_id,fingerprint,version)
            DO UPDATE SET status='running',owner=excluded.owner,lease_until=excluded.lease_until""",
            (batch_id, source_key, VERSION, token, time.time() + 3600,
             json.dumps(rows, ensure_ascii=False)))
    scripts = [_decode(r["result_json"], {}) for r in rows]
    deliveries = [_decode(r["delivery_json"], None) for r in rows]
    evidence = [_decode(r["evidence_json"], {}) for r in rows]
    plan, error = cached, ""
    audit = {"version": VERSION, "status": "review_required", "warnings": []}
    try:
        if any((r.get("output_language") or "zh") != "zh" for r in rows):
            # Translation uses protected names but can change prose lengths and
            # block grouping. Do not project Chinese scene indexes onto it.
            raise IdentityPlanError("跨语言批次需在翻译前对齐人物，本轮保留原稿并标记复核")
        request = build_request(scripts, evidence)
        if plan is None:
            plan, usage = ark_batch_identity_plan(request)
            with db() as connection:
                connection.execute("""UPDATE batch_identity_runs SET plan_json=?,usage_json=?
                    WHERE batch_id=? AND fingerprint=? AND version=? AND owner=?""",
                    (json.dumps(plan, ensure_ascii=False), json.dumps(usage, ensure_ascii=False),
                     batch_id, source_key, VERSION, token))
        aligned, audit = apply_plan(scripts, request, plan)
        delivery_sources = []
        for original, delivery, fixed in zip(scripts, deliveries, aligned):
            if delivery is None:
                delivery_sources.append(original)
            elif delivery == original:
                delivery_sources.append(delivery)
            else:
                # Project only if block indexes, text and labels are identical;
                # otherwise leave both copies untouched for explicit review.
                def shape(s):
                    return [[(b.get("type"),b.get("text"),b.get("speaker"),b.get("visibleSpeaker"))
                             for b in sc.get("blocks") or []] for sc in s.get("scenes") or []]
                if shape(original) != shape(delivery):
                    raise IdentityPlanError("交付稿与原稿的块结构不同，不能按原稿索引修改交付稿")
                delivery_sources.append(delivery)
        aligned_deliveries = apply_plan(delivery_sources, request, plan)[0]
        aligned_deliveries = [fixed if delivery is not None else None
                              for fixed, delivery in zip(aligned_deliveries, deliveries)]
        scripts, deliveries = aligned, aligned_deliveries
    except Exception as exc:
        usage = getattr(exc, "usage", None) or usage
        error = safe_error_text(exc)
        audit.update(status="review_required", warnings=[{"reason": error}])
        logger.warning("batch_identity_unresolved batch_id=%s error=%s", batch_id, error)
    with db() as connection:
        connection.execute("BEGIN IMMEDIATE") if not connection.in_transaction else None
        current = _rows(connection, batch_id)
        owner = connection.execute("SELECT owner FROM batch_identity_runs WHERE batch_id=? AND fingerprint=? AND version=?",
                                   (batch_id, source_key, VERSION)).fetchone()
        blocking = connection.execute("""SELECT 1 FROM tasks WHERE batch_id=?
            AND status NOT IN ('done','review','failed','finalizing') LIMIT 1""", (batch_id,)).fetchone()
        if not owner or owner["owner"] != token or blocking or fingerprint(current) != source_key:
            connection.execute("""UPDATE batch_identity_runs SET status='superseded',audit_json=?,error=?
                WHERE batch_id=? AND fingerprint=? AND version=? AND owner=?""",
                (json.dumps(audit, ensure_ascii=False), "Source changed; result not published",
                 batch_id, source_key, VERSION, token))
            return 0
        audit = {**audit, "sourceFingerprint": source_key, "usageTaskId": rows[0]["id"], "usage": usage}
        for i, (row, script, delivery) in enumerate(zip(rows, scripts, deliveries)):
            quality = _decode(row["quality_json"], {})
            quality["batchIdentity"] = audit
            # Final quality findings are additional to existing audio/content
            # findings; never clear unrelated warnings or claim all QA passed.
            if audit["status"] != "aligned":
                issue = {"tag": "人物身份连续性", "severity": "P0",
                         "description": "全剧人物对齐仍有未确认的身份或说话人，请查看批次人物检查。"}
                quality.setdefault("issues", []).append(issue)
                quality.setdefault("blockingIssues", []).append(issue)
                quality["automaticQualityStatus"] = "review_required"
                quality["deliveryStatus"] = "downloadable_with_findings"
                quality.setdefault("severityCounts", {})["P0"] = sum(
                    item.get("severity") == "P0" for item in quality["issues"])
            if i == 0 and usage:
                calls = quality.setdefault("providerUsage", {}).setdefault("calls", [])
                calls.append({**usage, "operation": "batch_identity", "batchId": batch_id})
                for key in ("input_tokens", "output_tokens", "total_tokens", "api_cost_rmb"):
                    if isinstance(usage.get(key), (int, float)):
                        connection.execute(f"UPDATE tasks SET {key}=COALESCE({key},0)+? WHERE id=?", (usage[key], row["id"]))
            connection.execute("""UPDATE tasks SET result_json=?,delivery_json=?,quality_json=?,
                status=CASE WHEN status='finalizing' THEN 'done' ELSE status END,
                stage=CASE WHEN status='finalizing' THEN 'done' ELSE stage END,
                progress_percent=CASE WHEN status='finalizing' THEN 100 ELSE progress_percent END,
                completed_at=COALESCE(completed_at,?),updated_at=? WHERE id=?""",
                (json.dumps(script, ensure_ascii=False), json.dumps(delivery, ensure_ascii=False) if delivery else row["delivery_json"],
                 json.dumps(quality, ensure_ascii=False), now_iso(), now_iso(), row["id"]))
        connection.execute("""UPDATE batch_identity_runs SET status='complete',audit_json=?,usage_json=?,error=?,lease_until=0
            WHERE batch_id=? AND fingerprint=? AND version=? AND owner=?""",
            (json.dumps(audit, ensure_ascii=False), json.dumps(usage, ensure_ascii=False), error,
             batch_id, source_key, VERSION, token))
        record_events(connection, [{"task_id": r["id"], "event_type": "completed" if audit["status"] == "aligned" else "completed_with_findings",
            "status": "done", "stage": "done", "progress_percent": 100,
            "message": "全剧人物身份对齐完成，剧本可下载" if audit["status"] == "aligned" else "识别完成，剧本可下载；人物身份仍有待复核提示"}
            for r in rows if r["status"] == "finalizing"])
    return len(rows)
