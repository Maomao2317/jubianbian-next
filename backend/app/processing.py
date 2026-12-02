"""Background task orchestration and provider fallback policy."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

from .config import (
    POINTS_PER_MINUTE,
    POINTS_PER_YUAN,
    ARK_API_KEY,
    ARK_API_KEYS,
    ARK_FALLBACK_ON_ERROR,
    ARK_LITE_MODEL,
    ARK_MIN_GROSS_MARGIN_RATIO,
    ARK_QUALITY_MIN_GROSS_MARGIN_RATIO,
    ARK_REVENUE_REALIZATION_RATIO,
    ARK_INFRA_RESERVE_RATIO,
    ARK_QUALITY_BUDGET_OVERRUN_RATIO,
    ARK_MODEL,
    ARK_MAX_IN_FLIGHT,
    ARK_ROUTING_MODE,
    ARK_TURBO_COST_SAFETY_FACTOR,
    ARK_TURBO_MODEL,
    MAX_DURATION_SECONDS,
    OPENAI_API_KEY,
    OPENAI_TEXT_MODEL,
    WORKER_CONCURRENCY,
    VIDEO_PROVIDER,
    GLM_API_KEY,
    GLM_MODEL,
    QWEN_API_KEY,
    QWEN_MODEL,
    QWEN_REASONING_EFFORT,
)
from .auth_store import db, now_iso
from .pricing import task_rate
from .evidence import collect_evidence, evidence_json, transcript_from_evidence
from .content_coverage import content_gaps, merge_gap_repair, repair_windows, valid_time
from .dialogue_recovery import dialogue_evidence_issues, recover_audio_blind_spots, recovery_windows
from .errors import ArkAcceptedResponseError, ArkError, is_account_balance_error
from .logging_setup import logger, safe_error_text
from .media import probe_duration
from .providers import ark_fallback_message, ark_prepare_video, ark_recognize, ark_recognize_range, ark_review_target_text, ark_task_id, openai_script, openai_transcribe
from .glm_provider import glm_prepare_video, glm_recognize, glm_recognize_range
from .qwen_provider import qwen_prepare_video, qwen_recognize, qwen_recognize_range
from .recognition_cache import RecognitionCache, recognition_cache, discard_local_proxy
from .rechecks import has_pending_recheck, mark_recheck_resolved, restore_recheck_snapshot
from .script import (
    apply_batch_character_context,
    evidence_comparison_text,
    has_screenplay_body,
    normalize_script,
    quality_gate,
    restore_evidence_boundary_segments,
    restore_transcript_gap_segments,
    restore_short_transcript_segments,
    restore_spoken_subtitles,
    script_quality,
    subtitle_aligned_evidence,
    suppress_redundant_subtitles,
)
from .storage import cleanup_materialized, is_object_uri, materialize_media
from .task_store import batch_character_context, mark_task_stage, reconcile_batch_character_continuity, record_task_event, task_row, update_task
from .translation import translate_delivery


# Collectors wait for CPU evidence queues. Give them their own bounded pool so
# they cannot occupy the general asyncio threads needed by uploads and Ark.
_evidence_collector_executor = ThreadPoolExecutor(max_workers=WORKER_CONCURRENCY, thread_name_prefix="jbb-collect")
# Small hosts may have fewer default asyncio threads than model slots. Keep
# long generation calls separate so all configured slots can run concurrently.
_model_executor = ThreadPoolExecutor(max_workers=ARK_MAX_IN_FLIGHT, thread_name_prefix="jbb-model")


async def _run_model_call(function: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    call = partial(copy_context().run, function, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(_model_executor, call)


def select_ark_route(duration_sec: float, evidence: dict[str, Any] | None) -> dict[str, Any]:
    """Choose the initial model and retain deterministic routing diagnostics.

    Production defaults to ``lite_first`` so every normal task gets the
    fastest, lowest-cost draft. Complexity signals are still recorded for
    audit and can drive the legacy ``complexity`` mode, while P0 quality gates
    decide whether a bounded corrective call is needed after the first draft.
    """
    duration = max(0.0, float(duration_sec or 0))
    score = 0
    reasons: list[str] = []
    if duration >= 90:
        score += 1
        reasons.append("duration>=90s")
    if duration >= 120:
        # Around two minutes, a Lite draft plus multiple physical Turbo repair
        # clips is slower and less reliable than starting on Turbo directly.
        score += 1
        reasons.append("duration>=120s")
    if duration >= 180:
        score += 1
        reasons.append("duration>=180s")
    sources = evidence.get("sources") if isinstance(evidence, dict) else []
    sources = [source for source in sources or [] if isinstance(source, dict)]
    audio = next((source for source in sources if source.get("kind") == "audio"), None)
    ocr = next((source for source in sources if source.get("kind") == "ocr"), None)
    keyframes = next((source for source in sources if source.get("kind") == "keyframes"), None)
    transcript_chars = sum(len(str(item.get("text") or "")) for item in (audio or {}).get("items", []) if isinstance(item, dict))
    ocr_items = len((ocr or {}).get("items") or [])
    if transcript_chars >= 800:
        score += 1
        reasons.append("transcript>=800chars")
    if ocr_items >= 3:
        # Several subtitle/name samples are useful evidence, not proof that
        # the episode needs the slower model.  Keep the signal for metrics but
        # let audio fidelity, duration and the post-generation quality gate
        # decide whether a Turbo pass is actually necessary.
        reasons.append("ocr>=3items")
    audio_available = bool(audio and audio.get("status") == "available")
    ocr_available = bool(ocr and ocr.get("status") == "available")
    if not audio_available:
        # Missing independent audio evidence is a real fidelity risk because
        # there is no second source against which to check short lines.
        score += 2
        reasons.append("audio_unavailable")
    if not ocr_available:
        # OCR is an optional subtitle/name aid on the current image. The
        # container can legitimately have no usable OCR frames while local
        # ASR is healthy; treating that as two extra complexity points sent
        # every short episode to the much slower Turbo model. Keep the fact
        # in the route metadata, but do not penalize a task that has audio
        # evidence. When both independent sources are absent, add one small
        # penalty so the conservative path still wins.
        reasons.append("ocr_unavailable_optional" if audio_available else "ocr_unavailable")
        if not audio_available:
            score += 1
    if (not audio or audio.get("status") != "available") and (not ocr or ocr.get("status") != "available"):
        reasons.append("independent_audio_and_ocr_unavailable")
    if not keyframes or keyframes.get("status") != "available":
        score += 1
        reasons.append("keyframes_unavailable")
    mode = ARK_ROUTING_MODE
    if mode in {"turbo", "turbo_only"}:
        use_turbo = True
        reasons.append("routing_mode=turbo")
    elif mode in {"lite", "lite_only", "lite_first"}:
        use_turbo = False
        reasons.append("routing_mode=lite_first" if mode == "lite_first" else "routing_mode=lite")
    else:
        use_turbo = score >= 2
    selected_model = (ARK_TURBO_MODEL if use_turbo else ARK_LITE_MODEL).strip() or ARK_MODEL
    return {
        "provider": "ark",
        "model": selected_model,
        "band": "complex" if use_turbo else "simple",
        "score": score,
        "reasons": reasons,
        "mode": mode,
    }


def _evaluate_quality(
    script: dict[str, Any],
    provider: str,
    evidence: dict[str, Any],
    route: dict[str, Any],
    *, recover_evidence: bool = True,
) -> tuple[dict[str, Any], bool, list[dict[str, Any]]]:
    # The provider is instructed to reuse the batch roster, but deterministic
    # label reconciliation is still required before QA.  It only changes
    # structured cast/speaker labels and never dialogue or action text.
    apply_batch_character_context(script, evidence)
    if recover_evidence and restore_spoken_subtitles(script, evidence):
        script.update(normalize_script(script, script.get("title") or "未命名视频"))
    evidence, subtitle_overrides = subtitle_aligned_evidence(script, evidence, update_script=recover_evidence)
    empty = {"segments": 0, "blocks": 0}
    boundary_recovered = restore_evidence_boundary_segments(script, evidence) if recover_evidence else empty
    gap_recovered = restore_transcript_gap_segments(script, evidence) if recover_evidence else empty
    short_recovered = restore_short_transcript_segments(script, evidence) if recover_evidence else empty
    if recover_evidence:
        suppress_redundant_subtitles(script)
    recovered = {
        "segments": boundary_recovered["segments"] + gap_recovered["segments"] + short_recovered["segments"],
        "blocks": boundary_recovered["blocks"] + gap_recovered["blocks"] + short_recovered["blocks"],
        "boundarySegments": boundary_recovered["segments"],
        "interiorGapSegments": gap_recovered["segments"],
        "shortSegments": short_recovered["segments"],
    }
    quality = script_quality(script, provider, evidence)
    extra_issues = dialogue_evidence_issues(script, evidence)
    if extra_issues:
        quality["issues"].extend(extra_issues)
        quality["blockingIssues"].extend(issue for issue in extra_issues if issue["severity"] == "P0")
        for level in ("P0", "P1"):
            quality["severityCounts"][level] += sum(issue["severity"] == level for issue in extra_issues)
        quality["warnings"] += len(extra_issues)
        quality["issueTags"] = list(dict.fromkeys(quality["issueTags"] + [issue["tag"] for issue in extra_issues]))
    if evidence.get("dialogueRecovery"):
        quality["dialogueRecovery"] = evidence["dialogueRecovery"]
    quality["shortDialogueRecovery"] = recovered
    quality["subtitlePrioritySegments"] = subtitle_overrides
    approved, blocking = quality_gate(quality)
    quality["deliveryStatus"] = "approved" if approved else "review_required"
    quality["automaticQualityStatus"] = "passed" if approved else "review_required"
    quality["blockingIssues"] = blocking
    quality["evidenceStatus"] = evidence.get("status")
    quality["evidenceSources"] = {
        source.get("kind"): source.get("status")
        for source in evidence.get("sources") or []
        if isinstance(source, dict)
    }
    quality["evidenceSummary"] = evidence.get("summary", "")
    quality["modelRoute"] = route["band"]
    quality["routingScore"] = route["score"]
    quality["routingReasons"] = route["reasons"]
    return quality, approved, blocking


def _merge_usage(*records: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "total_tokens"):
        values = [record.get(key) for record in records if isinstance(record.get(key), (int, float))]
        result[key] = int(sum(values)) if values else None
    result["api_cost_rmb"] = round(
        sum(float(record.get("api_cost_rmb") or 0) for record in records),
        6,
    )
    result["calls"] = [call for record in records for call in record.get("calls", [])]
    return result


def _row_number(row: Any, key: str, default: float = 0.0) -> float:
    try:
        value = row[key]
    except (KeyError, TypeError, IndexError):
        value = None
    return float(value) if isinstance(value, (int, float)) else default


def _task_language(row: Any, column: str, payload_key: str) -> str:
    """Read language fields from either a SQLite row or an API-shaped mapping."""
    try:
        value = row[column]
    except (KeyError, TypeError, IndexError):
        value = row.get(payload_key) if isinstance(row, dict) else None
    return str(value or "zh")


def _is_turbo_model(model: Any) -> bool:
    return "turbo" in str(model or "").casefold()


def _usage_has_paid_call(usage: Any) -> bool:
    if not isinstance(usage, dict):
        return False
    if any(isinstance(usage.get(key), (int, float)) and usage.get(key) > 0
           for key in ("input_tokens", "output_tokens", "total_tokens", "api_cost_rmb")):
        return True
    return any(isinstance(call, dict) for call in (usage.get("calls") or []))


def _quality_call_budget(
    row: Any,
    duration: float,
    scope_seconds: float,
    usage: dict[str, Any],
    model: str,
) -> dict[str, Any]:
    """Admit bounded corrective calls without crossing estimated break-even.

    The previous call's token counts are repriced for the requested model. A
    duration floor covers short prompts and provider accounting gaps, then a
    safety factor is applied. This guard does not replace final accounting.
    """
    billed_minutes = _row_number(row, "credits_used")
    if billed_minutes <= 0:
        billed_minutes = max(1.0, (max(0.0, duration) + 59.999) // 60)
    nominal_revenue = billed_minutes * task_rate(row) / POINTS_PER_YUAN
    revenue = nominal_revenue * ARK_REVENUE_REALIZATION_RATIO
    infra_reserve = revenue * ARK_INFRA_RESERVE_RATIO
    current_cost = max(0.0, float(usage.get("api_cost_rmb") or 0))
    whole_duration = max(1.0, float(duration or 0))
    scope = max(1.0, min(whole_duration, float(scope_seconds or whole_duration)))
    scale = min(1.0, max(0.1, scope / whole_duration))
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    token_estimate = 0.0
    turbo = _is_turbo_model(model)
    input_price, output_price = (3.0, 15.0) if turbo else (0.8, 2.7)
    if isinstance(input_tokens, (int, float)) or isinstance(output_tokens, (int, float)):
        token_estimate = (
            max(0.0, float(input_tokens or 0)) * input_price
            + max(0.0, float(output_tokens or 0)) * output_price
        ) / 1_000_000 * scale
    # Turbo video calls have a materially higher floor. Lite corrections are
    # intentionally tried first so a short task never needs a loss-making
    # Turbo call just to fix a small, well-localised issue.
    per_minute_floor = 0.18 if turbo else 0.06
    conservative_floor = per_minute_floor * max(0.5, scope / 60.0)
    estimated_call = max(token_estimate, conservative_floor) * ARK_TURBO_COST_SAFETY_FACTOR
    break_even_ceiling = max(0.0, revenue - infra_reserve)
    base_ceiling = max(0.0, revenue * (1.0 - ARK_QUALITY_MIN_GROSS_MARGIN_RATIO) - infra_reserve)
    overrun_ratio = max(0.0, min(0.03, ARK_QUALITY_BUDGET_OVERRUN_RATIO))
    cost_ceiling = min(break_even_ceiling, base_ceiling * (1.0 + overrun_ratio))
    projected_cost = current_cost + estimated_call
    allowed = projected_cost <= cost_ceiling
    return {
        "allowed": allowed,
        "revenueRmb": round(revenue, 6),
        "nominalRevenueRmb": round(nominal_revenue, 6),
        "revenueRealizationRatio": ARK_REVENUE_REALIZATION_RATIO,
        "infraReserveRmb": round(infra_reserve, 6),
        "currentCostRmb": round(current_cost, 6),
        "model": model,
        "tier": "turbo" if turbo else "lite",
        "estimatedCallCostRmb": round(estimated_call, 6),
        "projectedCostRmb": round(projected_cost, 6),
        "costCeilingRmb": round(cost_ceiling, 6),
        "baseCostCeilingRmb": round(base_ceiling, 6),
        "breakEvenCostCeilingRmb": round(break_even_ceiling, 6),
        "budgetOverrunRatio": overrun_ratio,
        "minimumGrossMargin": ARK_QUALITY_MIN_GROSS_MARGIN_RATIO,
        "normalMinimumGrossMargin": ARK_MIN_GROSS_MARGIN_RATIO,
        "scopeSeconds": round(scope, 3),
        "reason": "within_margin" if allowed else "minimum_margin_would_be_breached",
    }


def _turbo_upgrade_budget(
    row: Any,
    duration: float,
    scope_seconds: float,
    usage: dict[str, Any],
) -> dict[str, Any]:
    """Compatibility wrapper for callers and diagnostics that name Turbo."""
    return _quality_call_budget(
        row, duration, scope_seconds, usage, ARK_TURBO_MODEL.strip() or ARK_MODEL
    )


def _quality_failure(
    message: str,
    provider_code: str,
    usage: dict[str, Any],
    quality: dict[str, Any],
    candidate: dict[str, Any] | None = None,
) -> ArkError:
    error = ArkError(message, provider_code=provider_code)
    error.usage = dict(usage)
    error.quality = dict(quality)
    if candidate is not None:
        error.candidate = candidate
    return error


def _is_quality_gate_failure(error: BaseException) -> bool:
    """Separate non-deliverable model output from infrastructure failures.

    Quality failures keep their spend and candidate for auditing. Upload,
    account and other infrastructure failures retain the existing refund
    policy because they never produced a usable automatic result.
    """
    return str(getattr(error, "provider_code", "") or "") in {
        "empty_screenplay",
        "content_repair_incomplete",
        "quality_budget_guard",
        "quality_upgrade_exhausted",
    }


def _merge_content_repair_metadata(
    previous: dict[str, Any] | None,
    current: dict[str, Any],
) -> dict[str, Any]:
    """Keep the audit trail when a Lite repair is followed by one Turbo repair."""
    if not previous:
        return current
    merged = dict(current)
    for key in ("requestedRanges", "attemptedRanges", "completedRanges", "errors", "passes"):
        merged[key] = [*(previous.get(key) or []), *(current.get(key) or [])]
    merged["models"] = [
        *(previous.get("models") or ([previous.get("model")] if previous.get("model") else [])),
        *(current.get("models") or ([current.get("model")] if current.get("model") else [])),
    ]
    return merged


async def repair_content_gaps(
    path: Path, title: str, duration: float, script: dict[str, Any],
    evidence: dict[str, Any], route: dict[str, Any], *, cache: RecognitionCache | None = None,
    stop_event: asyncio.Event | None = None, task_attempt: int = 0,
    model: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Run one consolidated repair over all measured content gaps.

    The caller chooses Lite or Turbo. Consolidating disjoint windows may create
    a longer clip, but it prevents every gap from becoming a separate paid
    request. A later tier may retry only the still-missing range.
    """
    from copy import deepcopy
    from .content_coverage import normalize_additive_repair

    script = deepcopy(script)
    evidence = {**evidence, "durationSec": duration}
    initial_windows = repair_windows(content_gaps(script, duration))
    provider = route.get("provider", VIDEO_PROVIDER)
    selected_model = model or (QWEN_MODEL if provider == "qwen" else GLM_MODEL if provider == "glm" else (ARK_TURBO_MODEL.strip() or ARK_MODEL))
    recognize_range = qwen_recognize_range if provider == "qwen" else glm_recognize_range if provider == "glm" else ark_recognize_range
    metadata: dict[str, Any] = {
        "requestedRanges": initial_windows,
        "attemptedRanges": [],
        "completedRanges": [],
        "errors": [],
        "passes": [],
    }
    usage: dict[str, Any] = {}
    if initial_windows:
        window = {
            "startSec": min(item["startSec"] for item in initial_windows),
            "endSec": max(item["endSec"] for item in initial_windows),
        }
        pass_record: dict[str, Any] = {"pass": 1, "requestedRanges": initial_windows, "attempts": []}
        metadata["passes"].append(pass_record)
        if stop_event is not None and stop_event.is_set():
            stopped = {**window, "pass": 1, "error": "本批修订已停止，未发起新调用", "balanceError": False}
            metadata["errors"].append(stopped)
            pass_record["attempts"].append(stopped)
        else:
            cast = deepcopy(evidence.get("batchCharacterContext") or {})
            profiles = cast.setdefault("characterProfiles", [])
            names = {profile.get("name") for profile in profiles}
            profiles.extend(
                deepcopy(profile)
                for profile in script.get("characterProfiles") or []
                if profile.get("name") not in names
            )
            generation = max(0, int(task_attempt))
            attempt_record: dict[str, Any] = {**window, "pass": 1, "generation": generation}
            metadata["attemptedRanges"].append(attempt_record)
            pass_record["attempts"].append(attempt_record)
            try:
                clip, clip_usage, offset, clip_duration = await _run_model_call(
                    recognize_range,
                    path,
                    title,
                    duration,
                    {**evidence, "batchCharacterContext": cast},
                    selected_model,
                    window,
                    cache=cache,
                    repair_attempt=generation,
                )
                usage = _merge_usage(usage, clip_usage)
                candidate, added = merge_gap_repair(script, clip, window, offset, clip_duration)
                if not added:
                    raise ArkError("该缺段没有返回可定位的正文，已保留原稿并停止追加付费调用")
                script = normalize_additive_repair(script, candidate, title)
                remaining = content_gaps(script, duration)
                overlaps = [
                    gap for gap in remaining
                    if gap["startSec"] < window["endSec"] and gap["endSec"] > window["startSec"]
                ]
                attempt_record.update(addedBlocks=added, resolved=not overlaps, remainingRanges=overlaps)
                if not overlaps:
                    metadata["completedRanges"].append({**window, "pass": 1, "addedBlocks": added})
                if cache:
                    cache.save("content_repair_candidate", {"script": script, "metadata": metadata})
            except Exception as exc:
                usage = _merge_usage(usage, getattr(exc, "usage", {}))
                failure = {
                    **window,
                    "pass": 1,
                    "generation": generation,
                    "error": safe_error_text(exc),
                    "balanceError": is_account_balance_error(exc),
                    "providerCode": str(getattr(exc, "provider_code", "") or ""),
                    "statusCode": getattr(exc, "status_code", None),
                }
                attempt_record.update(failure)
                metadata["errors"].append(failure)
                logger.warning(
                    "content_repair_failed title=%s pass=1 start=%.1f end=%.1f error=%s",
                    title, window["startSec"], window["endSec"], safe_error_text(exc),
                )
                if is_account_balance_error(exc) and stop_event is not None:
                    stop_event.set()
    quality, _approved, _blocking = _evaluate_quality(
        script,
        provider,
        evidence,
        route,
        recover_evidence=False,
    )
    metadata["remainingRanges"] = content_gaps(script, duration)
    metadata["model"] = selected_model
    quality["contentRepair"] = metadata
    if cache:
        cache.save(
            "content_repair_candidate",
            {"script": script, "quality": quality, "usage": usage},
        )
    return script, quality, usage


def _issue_identity(issue: dict[str, Any]) -> str:
    return "|".join(
        str(issue.get(key) or "")
        for key in ("severity", "tag", "scene", "block", "description")
    )


def _review_regression_reason(initial: dict[str, Any], reviewed: dict[str, Any]) -> str | None:
    """Reject regressions in the evidence checks after automatic review.

    A full video review is allowed to change scene/action structure and its
    precision score can move slightly when it restores omitted lines.  The
    safety check still rejects lower transcript coverage. Dialogue/action
    counts describe structure and cannot prove that the words were retained.
    """
    initial_blocking = quality_gate(initial)[1]
    reviewed_blocking = quality_gate(reviewed)[1]
    if len(reviewed_blocking) > len(initial_blocking):
        return "more_blocking_issues"
    before_tags = {issue.get("tag") for issue in initial_blocking}
    if any(issue.get("tag") not in before_tags for issue in reviewed_blocking):
        return "new_blocking_issue_type"

    before_coverage = initial.get("transcriptCoverage")
    after_coverage = reviewed.get("transcriptCoverage")
    coverage_dropped = (
        isinstance(before_coverage, (int, float))
        and isinstance(after_coverage, (int, float))
        and after_coverage < before_coverage
    )
    if coverage_dropped:
        return "lower_transcriptCoverage"
    before_ocr, after_ocr = initial.get("ocrCoverage"), reviewed.get("ocrCoverage")
    if isinstance(before_ocr, (int, float)) and isinstance(after_ocr, (int, float)) and after_ocr < before_ocr:
        return "lower_ocrCoverage"
    return None


def _review_loses_visual_content(script: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Protect existing visual beats even if the review improves dialogue QA."""
    def visual_blocks(screenplay):
        for scene in screenplay.get("scenes") or []:
            for block in scene.get("blocks") or []:
                if block.get("suppressInOutput"):
                    continue
                kind = block.get("type")
                if kind == "screen_text" and block.get("screenType") in {"subtitle", "name_card", "scene_label"}:
                    continue
                if kind not in {"action", "screen_text", "transition"}:
                    continue
                text = evidence_comparison_text(block.get("text"))
                if text:
                    yield kind, text, block.get("startSec"), block.get("endSec")

    def overlaps(start, end, other_start, other_end):
        if not all(map(valid_time, (start, end, other_start, other_end))):
            return True
        # Allow rounding drift for a point event. Distinct adjacent action
        # spans cannot stand in for a dropped action on the same timeline.
        if start == end or other_start == other_end:
            return other_start <= end + 0.25 and other_end >= start - 0.25
        return max(start, other_start) < min(end, other_end)

    names = sorted({
        name for screenplay in (script, candidate)
        for profile in screenplay.get("characterProfiles") or []
        for label in [profile.get("name"), *(profile.get("aliases") or [])]
        if (name := evidence_comparison_text(label))
    }, key=len, reverse=True)

    def without_actor(text):
        for name in names:
            if text.startswith(name) and len(text) > len(name):
                return text[len(name):]
        return text

    reviewed_blocks = list(visual_blocks(candidate))
    for kind, original, start, end in visual_blocks(script):
        nearby = [
            text for other_kind, text, left, right in reviewed_blocks
            if kind == other_kind and overlaps(start, end, left, right)
        ]
        if not nearby:
            return True
        # Joining local blocks permits a review to split an existing beat.
        joined = "".join(nearby)
        if original in joined:
            continue
        # A corrected cast label may change the subject, while the wording
        # for the actual action, object and outcome should still be present.
        if kind != "action" or without_actor(original) not in joined:
            return True
    return False


def _review_acceptance_reason(initial, reviewed, script, candidate):
    regression = _review_regression_reason(initial, reviewed)
    if regression:
        return regression
    if _review_loses_visual_content(script, candidate):
        return "lost_visual_content"
    if quality_gate(reviewed)[0]:
        return None
    if script == candidate:
        return "no_effective_change"
    before, after = quality_gate(initial)[1], quality_gate(reviewed)[1]
    # Index shifts, rewritten descriptions and prettier actions are not a fix.
    improved = len(after) < len(before)
    improved = improved or any(type(initial.get(key)) in {int, float} and type(reviewed.get(key)) in {int, float}
                               and reviewed[key] > initial[key] for key in ("transcriptCoverage", "ocrCoverage"))
    return None if improved else "no_quality_progress"


def _review_scope_seconds(context, duration):
    from .providers import _review_clip_bounds
    bounds = _review_clip_bounds(context, duration)
    return bounds[1] - bounds[0] if bounds else duration


def _automated_review_context(
    script: dict[str, Any],
    blocking: list[dict[str, Any]],
    *,
    quality: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ranges = []
    for issue in blocking:
        start = issue.get("startSec")
        end = issue.get("endSec")
        if not isinstance(start, (int, float)) and not isinstance(end, (int, float)):
            scene_number, block_number = issue.get("scene"), issue.get("block")
            if type(scene_number) is int and type(block_number) is int and scene_number > 0 and block_number > 0:
                try:
                    block = script["scenes"][scene_number - 1]["blocks"][block_number - 1]
                    start, end = block.get("startSec"), block.get("endSec")
                except (IndexError, KeyError, TypeError):
                    pass
        if not isinstance(start, (int, float)) and not isinstance(end, (int, float)):
            continue
        if not isinstance(start, (int, float)):
            start = max(0.0, end - 3.0)
        if not isinstance(end, (int, float)):
            end = start + 3.0
        if not 0 <= start <= end:
            continue
        ranges.append({
            "startSec": start,
            "endSec": end,
            "contextStartSec": max(0.0, start - 2.0),
            "contextEndSec": end + 2.0,
            "tag": issue.get("tag"),
            "severity": issue.get("severity"),
        })
    # Normalized results contain several copies of each line and display-only
    # defaults. Keep the verbatim line and fidelity metadata once so review
    # spends its context on the video/issues rather than repeated JSON.
    block_keys = {
        "type", "text", "speaker", "visibleSpeaker", "mouthMoving", "speakerEvidence",
        "speechContinuity", "voiceSource",
        "textSource", "audioUnclear", "speechClarity",
        "voKind", "confidence", "uncertain", "inferred", "startSec", "endSec",
        "object", "result", "performance", "emotionType", "emotionEvidence",
        "emotionIntensity", "emotionTrigger", "emotionChange", "emotionTarget",
        "speechTone", "category", "source", "importance", "screenType", "transitionType",
        "suppressInOutput",
    }
    draft = {
        "title": script.get("title"),
        "characters": script.get("characters") or [],
        "characterProfiles": script.get("characterProfiles") or [],
        "scenes": [],
    }
    for scene_index, scene in enumerate(script.get("scenes") or []):
        compact_scene = {key: scene[key] for key in (
            "heading", "location", "timeOfDay", "interiorExterior", "segmentType", "characters",
        ) if key in scene}
        compact_scene["blocks"] = []
        compact_scene["sceneIndex"] = scene_index
        for block_index, block in enumerate(scene.get("blocks") or []):
            compact_block = {key: value for key, value in block.items() if key in block_keys and value not in (None, "")}
            compact_block["blockIndex"] = block_index
            if block.get("type") in {"dialogue", "vo"}:
                compact_block["text"] = ark_review_target_text(block)
            compact_scene["blocks"].append(compact_block)
        draft["scenes"].append(compact_scene)
    # Give the reviewer explicit original indices near each issue, including
    # the whole sentence eligible for replacement and valid insertion sides.
    timed_blocks = [
        (scene_index, block_index, block)
        for scene_index, scene in enumerate(script.get("scenes") or [])
        for block_index, block in enumerate(scene.get("blocks") or [])
        if type(block.get("startSec")) in {int, float} and type(block.get("endSec")) in {int, float}
        and 0 <= block["startSec"] <= block["endSec"]
    ]
    for window in ranges[:40]:
        left, right = window["startSec"] - 0.5, window["endSec"] + 0.5
        window["replacementTargets"] = [
            {"sceneIndex": scene_index, "blockIndex": block_index,
             "startSec": block["startSec"], "endSec": block["endSec"],
             "text": ark_review_target_text(block), "speaker": block.get("speaker")}
            for scene_index, block_index, block in timed_blocks
            if block.get("type") in {"dialogue", "vo"}
            and block["startSec"] <= right and block["endSec"] >= left
        ]
        anchors = []
        for operation, key, bound in (
            ("insert_before", "startSec", window["startSec"] - 0.5),
            ("insert_after", "endSec", window["endSec"] + 0.5),
        ):
            eligible = [item for item in timed_blocks if (
                item[2][key] >= bound if operation == "insert_before" else item[2][key] <= bound
            )]
            if eligible:
                scene_index, block_index, block = min(eligible, key=lambda item: abs(item[2][key] - bound))
                anchors.append({"sceneIndex": scene_index, "blockIndex": block_index, "operation": operation,
                                "startSec": block["startSec"], "endSec": block["endSec"]})
        window["insertionAnchors"] = anchors
    # A nearly empty screenplay needs its missing scenes reconstructed from
    # the video. Local patches cannot safely create that scene structure, and
    # truncating their ranges used to exclude the end of an episode entirely.
    # Keep ordinary, isolated omissions on the bounded patch path.
    coverage = (quality or {}).get("transcriptCoverage")
    missing = [window for window in ranges if window["tag"] == "疑似漏台词片段"]
    extensive_loss = (
        type(coverage) in {int, float} and coverage < 55
        and len(missing) >= 3
        and max(window["endSec"] for window in missing) - min(window["startSec"] for window in missing) >= 20
    )
    tail_gap = (quality or {}).get("tailGapSec")
    tail_loss = isinstance(tail_gap, (int, float)) and tail_gap >= 8
    full_review = not ranges or extensive_loss or tail_loss or len(missing) > 40
    return {
        "scope": "full_video_with_issue_ranges" if full_review else "issue_patches",
        "issues": blocking if full_review else blocking[:40],
        "ranges": ranges if full_review else ranges[:40],
        **({"reviewReason": "tail_content_loss" if tail_loss else "extensive_content_loss"}
           if extensive_loss or tail_loss or len(missing) > 40 else {}),
        "draft": draft,
        "_sourceScript": script,
    }


def _needs_automated_content_review(quality: dict[str, Any]) -> bool:
    """Spend an upgrade only for a delivery-blocking source-fidelity issue."""
    return not quality_gate(quality)[0]


def _automated_review_issues(quality: dict[str, Any]) -> list[dict[str, Any]]:
    # P1/P2 findings remain visible for editors but never justify an extra
    # Turbo bill.  quality_gate is the single definition of a delivery blocker.
    return quality_gate(quality)[1]


async def _focused_dialogue_review(row, path, duration, script, quality, evidence, route,
                                   usage, model, prepared_video, recognize):
    attempts = []
    visited = []
    for _ in range(2):
        issues = [issue for issue in _automated_review_issues(quality)
                  if issue.get("tag") in {"疑似漏台词片段", "字幕对白遗漏", "字幕语音待核实", "漏台词", "台词字词需核对"}]
        windows = recovery_windows(issues, duration, limit=40, max_seconds=24)
        window = next((item for item in windows if not any(
            item["startSec"] < old["endSec"] and old["startSec"] < item["endSec"] for old in visited)), None)
        if window is None:
            break
        visited.append(window)
        local_issues = [issue for issue in issues if type(issue.get("startSec")) in {int, float}
                        and type(issue.get("endSec")) in {int, float}
                        and issue["startSec"] >= window["startSec"]
                        and issue["endSec"] <= window["endSec"]]
        if not local_issues:
            continue
        context = _automated_review_context(script, local_issues)
        context["requirePhysicalClip"] = True
        scope = _review_scope_seconds(context, duration)
        # Replacement targets may expand the media bounds. Account for that
        # actual envelope, and never widen a local fallback to a full replay.
        if scope > 32:
            attempts.append({**window, "accepted": False, "reason": "physical_scope_too_wide"})
            continue
        budget = _quality_call_budget(row, duration, scope, usage, model)
        attempt = {**window, "scopeSeconds": scope, "profitGuard": budget, "accepted": False}
        attempts.append(attempt)
        if not budget["allowed"]:
            attempt["reason"] = "minimum_margin_would_be_breached"
            break
        attempt["called"] = True
        try:
            candidate, candidate_usage = await _run_model_call(
                recognize, path, row["title"], duration, evidence, model,
                review_context=context, prepared_video=prepared_video,
            )
            usage = _merge_usage(usage, candidate_usage)
            candidate = normalize_script(candidate, row["title"])
            candidate_quality, _, _ = _evaluate_quality(candidate, "ark", evidence, route)
            reason = _review_acceptance_reason(quality, candidate_quality, script, candidate)
            attempt.update(accepted=reason is None, reason=reason or "quality_improved")
            if reason is None:
                for key in ("contentRepair", "profitGuard", "turboProfitGuard", "finalLiteProfitGuard"):
                    if key in quality:
                        candidate_quality[key] = quality[key]
                script, quality = candidate, candidate_quality
        except ArkError as exc:
            usage = _merge_usage(usage, getattr(exc, "usage", {}))
            attempt.update(reason="provider_error", error=safe_error_text(exc))
            if is_account_balance_error(exc) or isinstance(exc, ArkAcceptedResponseError) and exc.unresolved:
                break
    return script, quality, usage, attempts


def _is_lite_model_unavailable(error: ArkError) -> bool:
    if isinstance(error, ArkAcceptedResponseError):
        return False
    text = f"{error} {error.provider_code}".casefold()
    return error.status_code in {400, 404} and any(
        marker in text
        for marker in ("modelnotopen", "model_not_open", "not active", "not found", "未激活", "未找到")
    )


def _is_non_retryable_provider_error(error: BaseException) -> bool:
    if isinstance(error, ArkAcceptedResponseError):
        return True
    if getattr(error, "provider_code", "") in {
        "empty_screenplay", "glm_configuration", "provider_configuration", "glm_api_error",
        "qwen_configuration", "qwen_api_error",
        "content_repair_incomplete", "quality_budget_guard", "quality_upgrade_exhausted",
        "profit_budget_guard",
    }:
        return True
    if str(getattr(error, "provider_code", "")).startswith("translation_"):
        return True
    # Once a provider has accepted a paid generation, replaying the whole task
    # can only increase cost and may repeat the same quality failure. Preserve
    # the usage for accounting and require an explicit human retry instead.
    if _usage_has_paid_call(getattr(error, "usage", None)):
        return True
    if is_account_balance_error(error):
        return True
    provider_code = str(getattr(error, "provider_code", ""))
    if provider_code in {"video_upload_capacity_timeout", "video_proxy_capacity_timeout"}:
        # Admission failed before a request was sent, so the bounded task retry
        # cannot duplicate an accepted upload or model request.
        return False
    if provider_code.startswith(("video_proxy_", "video_source_", "video_upload_")):
        return True
    text = str(error).casefold()
    status_code = getattr(error, "status_code", None)
    size_limit_failure = status_code in {400, 413} and any(
        marker in text
        for marker in ("exceeds the limit", "exceeds limit", "input video", "video size", "request entity too large", "50 mib", "50 mb")
    )
    if size_limit_failure:
        return True
    return any(
        marker in text
        for marker in (
            "modelnotopen",
            "model_not_open",
            "not active",
            "未激活",
        )
    )


def _task_error_message(error: BaseException) -> str:
    if getattr(error, "provider_code", "") == "empty_screenplay":
        return str(error)
    if is_account_balance_error(error):
        return ({"glm": "智谱", "qwen": "千问"}.get(VIDEO_PROVIDER, "方舟")) + "账户欠费或余额不足，已停止无效重试；请管理员恢复账户后重新识别，原片和已采集结果已保留。"
    if str(getattr(error, "provider_code", "")).startswith(("glm_", "qwen_")):
        return safe_error_text(error)
    if str(getattr(error, "provider_code", "")).startswith(("video_proxy_", "video_source_", "video_upload_")):
        return safe_error_text(error)
    text = str(error).casefold()
    if getattr(error, "status_code", None) in {400, 413} and any(
        marker in text
        for marker in ("exceeds the limit", "exceeds limit", "input video", "video size", "request entity too large", "50 mib", "50 mb")
    ):
        return "视频文件超过方舟单次输入上限，已停止无效重试；请重新处理（系统将先压缩大视频再提交）。"
    if _is_non_retryable_provider_error(error) and any(
        marker in text for marker in ("modelnotopen", "model_not_open", "not active", "未激活")
    ):
        return "当前 Lite 模型未启用，已停止重复重试；请启用该模型或改用 Turbo 后再识别。"
    if _is_non_retryable_provider_error(error):
        return safe_error_text(error)
    if any(marker in text for marker in ("timed out", "timeout", "超时")):
        return ({"glm": "智谱", "qwen": "千问"}.get(VIDEO_PROVIDER, "方舟")) + "识别暂时超时，自动恢复与重试均未成功；请稍后重新识别。"
    return safe_error_text(error)


# Provider selection and fallback policy live here; HTTP routes only enqueue work.
def _media_progress_callback(task_id: str):
    last_stage = ""
    last_percent = -1
    last_write = 0.0
    stage_started = time.monotonic()
    stages = {
        "source_download_wait": (6, "等待读取原视频"),
        "source_download": (6, "正在读取原视频"),
        "compression_queued": (16, "等待服务器压缩"),
        "compressing": (16, "正在服务器压缩视频"),
        "video_upload_wait": (32, "正在等待识别上传通道"),
        "video_upload": (32, "正在提交识别视频"),
        "video_upload_retry": (32, "识别视频上传重试中"),
        "video_upload_capacity_timeout": (32, "识别上传通道繁忙，系统将自动恢复"),
        "video_read_retry": (62, "正在重新读取识别视频"),
        "video_preparing": (36, "正在准备识别视频"),
        "evidence_wait": (40, "正在等待语音和字幕采集完成"),
        "vision": (62, "正在识别画面、人物与对白"),
    }

    def progress(stage: str, percent: int | None) -> None:
        nonlocal last_stage, last_percent, last_write, stage_started
        now = time.monotonic()
        changed_stage = stage != last_stage
        if changed_stage:
            if last_stage:
                logger.info(
                    "task_media_stage_duration task_id=%s stage=%s duration_ms=%.1f",
                    task_id, last_stage, (now - stage_started) * 1000,
                )
            last_stage, last_percent, stage_started = stage, -1, now
        if stage not in stages:
            return
        value = max(0, min(100, int(percent or 0)))
        if not changed_stage and (value <= last_percent or (value < 100 and now - last_write < 1.0)):
            return
        overall, message = stages[stage]
        if stage == "compressing":
            overall += int(value * 0.14)
        elif stage == "source_download":
            overall += int(value * 0.08)
        elif stage == "video_upload":
            overall += int(value * 0.03)
        # Stage percentages are real media progress, not the whole task's
        # progress. Keep writes to at most once/second and events to transitions.
        update_task(task_id, stage=stage, progress_percent=overall,
                    stage_progress_percent=value if percent is not None and stage in {"compressing", "source_download", "video_upload"} else None)
        if changed_stage:
            record_task_event(task_id, "stage", message, status="running", stage=stage, progress_percent=overall)
        last_percent, last_write = value, now

    return progress


def _collect_task_evidence(
    path: Path, title: str, duration: float, cache: RecognitionCache | None, source_language: str = "zh",
) -> dict[str, Any]:
    cached = cache.load("evidence") if cache is not None else None
    evidence = collect_evidence(
        path, title, duration, source_language=source_language,
        **({"cached_evidence": cached} if cached else {}),
    )
    if cache is not None:
        cache.save("evidence", evidence)
    return evidence


async def run_recognizer(row: sqlite3.Row) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Collect evidence and use the explicitly configured provider."""
    if VIDEO_PROVIDER not in {"ark", "glm", "qwen"}:
        raise ArkError("视频模型供应商配置无效", provider_code="provider_configuration")
    if VIDEO_PROVIDER == "glm" and not GLM_API_KEY:
        raise ArkError("未配置智谱 API Key", provider_code="glm_configuration")
    if VIDEO_PROVIDER == "qwen" and not QWEN_API_KEY:
        raise ArkError("未配置千问 API Key", provider_code="qwen_configuration")
    progress = _media_progress_callback(row["id"])
    cache = await asyncio.to_thread(recognition_cache, row["id"], row["stored_path"])
    path, materialized_dir = await asyncio.to_thread(materialize_media, row["stored_path"], row["id"], progress_callback=progress)
    duration = float(row["duration_sec"] or 0)
    try:
        probed = await asyncio.to_thread(probe_duration, path)
        if probed:
            if probed > MAX_DURATION_SECONDS:
                raise ArkError("视频实际时长超过系统允许的单集上限")
            duration = probed
            update_task(row["id"], duration_sec=duration)

        # Video upload/preprocessing does not depend on ASR/OCR.  Starting it
        # alongside evidence collection hides the network latency, and the
        # resulting file_id is reused by a possible Turbo review.
        mark_task_stage(row["id"], status="running", stage="transcribing", progress_percent=16, message="正在采集语音和字幕证据")
        evidence_task = asyncio.get_running_loop().run_in_executor(
            _evidence_collector_executor, copy_context().run,
            _collect_task_evidence, path, row["title"], duration, cache,
            str(row["source_language"] or "zh") if "source_language" in row.keys() else "zh",
        )

        async def prepare_media() -> dict[str, Any]:
            prepared = await asyncio.to_thread(
                qwen_prepare_video if VIDEO_PROVIDER == "qwen" else glm_prepare_video if VIDEO_PROVIDER == "glm" else ark_prepare_video, path, duration,
                progress_callback=progress, cache=cache,
                **({"source_uri": row["stored_path"]} if is_object_uri(row["stored_path"]) else {}),
            )
            if not evidence_task.done():
                progress("evidence_wait", None)
            return prepared

        prepare_task = (
            asyncio.create_task(prepare_media())
            if VIDEO_PROVIDER in {"glm", "qwen"} or ARK_API_KEYS
            else None
        )
        # Both workers own the materialized source until they finish, including
        # failures. Never clean it up while compression is still using it.
        results = await asyncio.gather(evidence_task, *([prepare_task] if prepare_task else []), return_exceptions=True)
        if isinstance(results[0], BaseException):
            raise results[0]
        evidence = {**results[0], "durationSec": duration}
        cast_context = await asyncio.to_thread(batch_character_context, row)
        if cast_context:
            evidence = {**evidence, "batchCharacterContext": cast_context}
        prepared_video: dict[str, Any] | None = None
        prepare_error: ArkError | None = None
        if prepare_task is not None:
            try:
                if isinstance(results[1], BaseException):
                    raise results[1]
                prepared_video = results[1]
            except ArkError as exc:
                prepare_error = exc
        route = ({"provider": "qwen", "model": QWEN_MODEL, "band": "qwen_high", "score": 0,
                  "reasons": ["explicit_qwen_only", "reasoning_effort=" + QWEN_REASONING_EFFORT], "mode": "qwen"}
                 if VIDEO_PROVIDER == "qwen" else {"provider": "glm", "model": GLM_MODEL, "band": "glm_max", "score": 0,
                  "reasons": ["explicit_glm_only", "reasoning_effort=max"], "mode": "glm"}
                 if VIDEO_PROVIDER == "glm" else select_ark_route(duration, evidence))
        return await _run_recognizer_with_media(
            row,
            path,
            duration,
            evidence,
            route,
            prepared_video,
            prepare_error,
        )
    finally:
        await asyncio.to_thread(cleanup_materialized, materialized_dir)


async def _run_recognizer_with_media(
    row: sqlite3.Row,
    path: Path,
    duration: float,
    evidence: dict[str, Any],
    route: dict[str, Any],
    prepared_video: dict[str, Any] | None,
    prepare_error: ArkError | None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    provider = route.get("provider", VIDEO_PROVIDER)
    is_isolated = provider in {"glm", "qwen"}
    recognize = qwen_recognize if provider == "qwen" else glm_recognize if provider == "glm" else ark_recognize
    ark_error: ArkError | None = prepare_error
    if (is_isolated or ARK_API_KEYS) and prepared_video is not None:
        mark_task_stage(row["id"], status="running", stage="vision", progress_percent=62, message="正在识别画面、人物与对白")
        ark_script: dict[str, Any] | None = None
        ark_usage_data: dict[str, Any] | None = None
        try:
            ark_script, ark_usage_data = await _run_model_call(
                recognize,
                path,
                row["title"],
                duration,
                evidence,
                route["model"],
                prepared_video=prepared_video,
            )
        except ArkError as exc:
            ark_error = exc
            turbo_model = ARK_TURBO_MODEL.strip() or ARK_MODEL
            if not is_isolated and route["model"] == ARK_LITE_MODEL.strip() and turbo_model and turbo_model != route["model"] and _is_lite_model_unavailable(exc):
                failure_usage = getattr(exc, "usage", {})
                if not isinstance(failure_usage, dict):
                    failure_usage = {}
                fallback_budget = _quality_call_budget(
                    row, duration, duration, failure_usage, turbo_model
                )
                if not fallback_budget["allowed"]:
                    budget_error = ArkError(
                        "Lite 模型当前不可用，Turbo 回退会低于最低毛利率，已停止额外调用。",
                        provider_code="profit_budget_guard",
                    )
                    budget_error.usage = dict(failure_usage)
                    budget_error.profit_guard = fallback_budget
                    raise budget_error from exc
                logger.warning(
                    "provider_fallback provider=ark reason=lite_model_unavailable task_id=%s from_model=%s to_model=%s",
                    row["id"],
                    route["model"],
                    turbo_model,
                )
                try:
                    ark_script, ark_usage_data = await _run_model_call(
                        ark_recognize,
                        path,
                        row["title"],
                        duration,
                        evidence,
                        turbo_model,
                        prepared_video=prepared_video,
                    )
                    route = {
                        **route,
                        "model": turbo_model,
                        "band": "turbo_fallback",
                        "reasons": [*route["reasons"], "lite_model_unavailable_fallback_turbo"],
                    }
                    ark_error = None
                except ArkError as turbo_exc:
                    ark_error = turbo_exc
            if ark_script is None:
                logger.warning(
                    "provider_failed provider=%s task_id=%s status_code=%s error=%s",
                    provider,
                    row["id"],
                    ark_error.status_code if ark_error else None,
                    safe_error_text(ark_error) if ark_error else "unknown",
                )
                if (is_isolated or getattr(ark_error, "provider_code", "") == "empty_screenplay"
                        or (isinstance(ark_error, ArkAcceptedResponseError) and ark_error.unresolved)
                        or not ARK_FALLBACK_ON_ERROR or not OPENAI_API_KEY):
                    raise ark_error or exc
        if ark_script is not None and ark_usage_data is not None:
            script = normalize_script(ark_script, row["title"])
            if not has_screenplay_body(script):
                raise ArkError("未生成可用剧本正文，已保留原始视频和已有版本。", provider_code="empty_screenplay")
            evidence = await asyncio.get_running_loop().run_in_executor(
                _evidence_collector_executor,
                partial(recover_audio_blind_spots, path, duration, script, evidence, prepared_video.get("_cache")),
            )
            quality, _approved, blocking = _evaluate_quality(script, provider, evidence, route)
            initial_model = route["model"]
            final_model = initial_model
            final_usage = dict(ark_usage_data)
            review_metadata: dict[str, Any] = {
                "initialModel": initial_model,
                "reviewModel": None,
                "attemptCount": 1,
                "triggeringIssues": blocking,
                "resolvedIssues": [],
                "unresolvedIssues": blocking,
                "reviewScope": None,
            }
            turbo_upgrade_used = not is_isolated and _is_turbo_model(initial_model)
            post_turbo_lite_used = False
            post_turbo_lite_repair_attempts = 0

            turbo_model = (QWEN_MODEL if provider == "qwen" else GLM_MODEL) if is_isolated else (ARK_TURBO_MODEL.strip() or ARK_MODEL)
            has_content_gaps = bool(quality.get("contentGapRanges"))
            lite_fallback_to_turbo = (
                not is_isolated
                and route.get("band") == "turbo_fallback"
                and _is_turbo_model(initial_model)
            )
            explicit_lite_route = route.get("mode") in {"lite", "lite_only"}
            if has_content_gaps and turbo_model and (not explicit_lite_route or lite_fallback_to_turbo):
                row_keys = row.keys() if hasattr(row, "keys") else ()
                task_attempt = int(row["attempts"] or 0) if "attempts" in row_keys else 0
                if is_isolated:
                    repair_models = [turbo_model]
                elif route.get("mode") == "lite_first" and not _is_turbo_model(initial_model):
                    # Keep normal traffic Lite-dominant. A hard gap may use a
                    # single Turbo pass, followed by one cheaper Lite cleanup
                    # over only the still-missing range.
                    repair_models = [initial_model]
                    if turbo_model != initial_model:
                        repair_models.extend((turbo_model, initial_model))
                elif not turbo_upgrade_used:
                    repair_models = [turbo_model]
                    lite_model = ARK_LITE_MODEL.strip()
                    if lite_model and not _is_turbo_model(lite_model):
                        # A rejected or incomplete Turbo repair must still
                        # leave two bounded Lite attempts for the remaining
                        # physical range. Each attempt gets a fresh budget
                        # check below, so this cannot become an open retry loop.
                        repair_models.extend(
                            (lite_model, lite_model) if lite_model != turbo_model else (lite_model,)
                        )
                else:
                    # A Turbo draft can still omit a well-localised range. Give
                    # that range one quality-first Turbo repair when the margin
                    # guard admits it, then retain two bounded Lite attempts for
                    # partial output or a transient range failure.
                    lite_model = ARK_LITE_MODEL.strip()
                    repair_models = [turbo_model]
                    if (
                        not lite_fallback_to_turbo
                        and lite_model
                        and not _is_turbo_model(lite_model)
                    ):
                        repair_models.extend((lite_model, lite_model))
                repair_metadata: dict[str, Any] | None = None
                profit_guards: list[dict[str, Any]] = []
                for repair_index, repair_model in enumerate(repair_models):
                    if not quality.get("contentGapRanges"):
                        break
                    post_turbo_gap_repair = (
                        not is_isolated
                        and repair_index == 0
                        and _is_turbo_model(initial_model)
                        and repair_model == turbo_model
                    )
                    if (
                        not is_isolated
                        and _is_turbo_model(repair_model)
                        and turbo_upgrade_used
                        and not post_turbo_gap_repair
                    ):
                        continue
                    gap_ranges = quality.get("contentGapRanges") or []
                    repair_scope = (
                        max(float(item["endSec"]) for item in gap_ranges)
                        - min(float(item["startSec"]) for item in gap_ranges)
                        if gap_ranges else duration
                    )
                    if not is_isolated:
                        budget = _quality_call_budget(
                            row, duration, repair_scope, final_usage, repair_model
                        )
                        profit_guards.append(budget)
                        if not budget["allowed"]:
                            # A rejected Turbo estimate can still leave room
                            # for the following Lite cleanup. If Lite itself
                            # is unaffordable, no later tier can be admitted.
                            if _is_turbo_model(repair_model):
                                continue
                            break
                    if not is_isolated and turbo_upgrade_used and not _is_turbo_model(repair_model):
                        if post_turbo_lite_repair_attempts >= 2:
                            break
                        # Count attempts before entering provider code. One
                        # retry is permitted, including after a failed or
                        # partial first Lite repair, but never a third call.
                        post_turbo_lite_repair_attempts += 1
                        post_turbo_lite_used = True
                    if not is_isolated and _is_turbo_model(repair_model):
                        # Turbo is also attempt-limited, including provider
                        # failures, so no later branch can silently retry it.
                        turbo_upgrade_used = True
                    mark_task_stage(
                        row["id"], status="running", stage="repairing", progress_percent=72,
                        message="正在用 Lite 优先核对并补全缺失片段",
                    )
                    previous_metadata = repair_metadata
                    script, quality, repair_usage = await repair_content_gaps(
                        path, row["title"], duration, script, evidence, route,
                        cache=prepared_video.get("_cache"),
                        task_attempt=task_attempt + repair_index,
                        model=repair_model,
                    )
                    repair_metadata = _merge_content_repair_metadata(
                        previous_metadata, quality["contentRepair"]
                    )
                    quality["contentRepair"] = repair_metadata
                    final_usage = _merge_usage(final_usage, repair_usage)
                    final_model = repair_model
                if profit_guards:
                    quality["profitGuards"] = profit_guards
                    review_metadata["profitGuards"] = profit_guards
                repair_metadata = quality.get("contentRepair") or {
                    "attemptedRanges": [], "errors": [],
                    "remainingRanges": quality.get("contentGapRanges") or [],
                }
                attempted_ranges = repair_metadata.get("attemptedRanges") or []
                review_metadata.update({
                    "reviewModel": final_model if attempted_ranges else None,
                    "attemptCount": 1 + len(attempted_ranges),
                    "reviewScope": "missing_video_segments",
                    "unresolvedIssues": quality.get("blockingIssues", []),
                })
                if repair_metadata["remainingRanges"]:
                    # A repair limit or provider failure must never hide an
                    # existing draft. Preserve the gaps for owner review.
                    quality["deliveryStatus"] = "review_required"
                    review_metadata["unresolvedIssues"] = quality.get("blockingIssues", [])
                    review_metadata["retainedDraftReason"] = "unresolved_content_gaps"
            identity_review_needed = any(
                issue.get("tag") == "人物身份连续性" and issue.get("severity") == "P0"
                for issue in quality.get("issues") or [] if isinstance(issue, dict)
            )
            # Explicit lite routing normally avoids the extra review call. A
            # suspected cast-name drift is the exception: review it with the
            # already selected model so the correction is written into the
            # screenplay instead of being left as a user-facing TODO.
            review_model = (
                route["model"] if (
                    route.get("mode") == "lite_first"
                    or route.get("mode") in {"lite", "lite_only"} and identity_review_needed
                )
                else turbo_model
            )
            may_auto_review = (
                not quality.get("contentGapRanges") and _needs_automated_content_review(quality)
                and (not has_content_gaps or not quality_gate(quality)[0])
                and not any(error.get("balanceError") for error in quality.get("contentRepair", {}).get("errors", []))
                and (route.get("mode") not in {"lite", "lite_only"} or identity_review_needed)
                and (
                    is_isolated
                    or not turbo_upgrade_used
                    or _is_turbo_model(initial_model)
                    or review_model == route["model"]
                    and not _is_turbo_model(review_model)
                    and not post_turbo_lite_used
                )
                and bool(review_model)
            )
            review_issues: list[dict[str, Any]] = []
            context: dict[str, Any] | None = None
            if may_auto_review:
                review_issues = _automated_review_issues(quality)
                context = _automated_review_context(script, review_issues, quality=quality)
                if not is_isolated:
                    review_scope = _review_scope_seconds(context, duration)
                    context["requirePhysicalClip"] = review_scope < duration
                    budget = _quality_call_budget(
                        row, duration, review_scope, final_usage, review_model
                    )
                    quality["profitGuard"] = budget
                    review_metadata["profitGuard"] = budget
                    if not budget["allowed"]:
                        may_auto_review = False
                        review_metadata.update({
                            "reviewModel": None,
                            "reviewScope": context["scope"],
                            "triggeringIssues": review_issues,
                            "unresolvedIssues": review_issues,
                            "skippedReason": "minimum_margin_would_be_breached",
                        })
            if may_auto_review:
                mark_task_stage(row["id"], status="running", stage="reviewing", progress_percent=78,
                                message="正在复核台词和画面内容")
                assert context is not None
                review_metadata.update({
                    "reviewModel": review_model,
                    "attemptCount": review_metadata["attemptCount"] + 1,
                    "reviewScope": context["scope"],
                    "triggeringIssues": review_issues,
                })
                logger.info(
                    "provider_review provider=%s task_id=%s from_model=%s to_model=%s issues=%s",
                    provider,
                    row["id"],
                    initial_model,
                    review_model,
                    len(review_issues),
                )
                try:
                    if not is_isolated and turbo_upgrade_used and not _is_turbo_model(review_model):
                        post_turbo_lite_used = True
                    if not is_isolated and _is_turbo_model(review_model):
                        turbo_upgrade_used = True
                    reviewed_script, reviewed_usage = await _run_model_call(
                        recognize,
                        path,
                        row["title"],
                        duration,
                        evidence,
                        review_model,
                        review_context=context,
                        prepared_video=prepared_video,
                    )
                    review_route = {
                        **route,
                        "model": review_model,
                        "band": (
                            ("qwen_high_review" if provider == "qwen" else "glm_max_review") if is_isolated else "same_model_identity_review"
                            if review_model == route["model"] else "turbo_review"
                        ),
                        "reasons": [
                            *route["reasons"],
                            provider + "_quality_review" if is_isolated else
                            "identity_continuity_same_model_review" if review_model == route["model"] else
                            "lite_quality_gate_failed_turbo_review",
                        ],
                    }
                    reviewed_script = normalize_script(reviewed_script, row["title"])
                    reviewed_quality, _reviewed_approved, _reviewed_blocking = _evaluate_quality(
                        reviewed_script,
                        provider,
                        evidence,
                        review_route,
                    )
                    reviewed_content_issues = _automated_review_issues(reviewed_quality)
                    final_usage = _merge_usage(final_usage, reviewed_usage)
                    regression = _review_acceptance_reason(quality, reviewed_quality, script, reviewed_script)
                    review_metadata["accepted"] = regression is None
                    if regression:
                        review_metadata["retainedDraftReason"] = regression
                        review_metadata["unresolvedIssues"] = review_issues
                        logger.warning("provider_review_retained_draft task_id=%s reason=%s", row["id"], regression)
                    else:
                        unresolved_ids = {_issue_identity(issue) for issue in reviewed_content_issues}
                        review_metadata["resolvedIssues"] = [
                            issue for issue in review_issues if _issue_identity(issue) not in unresolved_ids
                        ]
                        review_metadata["unresolvedIssues"] = reviewed_content_issues
                        script = reviewed_script
                        if "contentRepair" in quality:
                            reviewed_quality["contentRepair"] = quality["contentRepair"]
                        quality = reviewed_quality
                        final_model = review_model
                except ArkError as review_exc:
                    final_usage = _merge_usage(final_usage, getattr(review_exc, "usage", {}))
                    review_metadata["reviewError"] = safe_error_text(review_exc)
                    quality["warning"] = (({"glm": "智谱", "qwen": "千问"}[provider] + "自动复核失败，已保留初稿并记录复核提示。") if is_isolated else (
                        "自动复核失败，候选稿已保留并继续由质量门禁自动处理。" if not quality_gate(quality)[0]
                        else "Turbo 自动复核失败，已保留通过 P0 门禁的 Lite 结果并记录提示。"))
                    logger.warning(
                        "provider_review_failed provider=%s task_id=%s error=%s",
                        provider,
                        row["id"],
                        safe_error_text(review_exc),
                    )

            # Lite-first quality repair is intentionally a two-tier funnel:
            # one focused Lite correction comes before the only permitted
            # Turbo upgrade. This keeps normal batches Lite-dominant while
            # still giving a hard P0 blocker the stronger model when margin
            # remains.
            needs_turbo_followup = (
                not is_isolated
                and route.get("mode") == "lite_first"
                and not turbo_upgrade_used
                and not quality.get("contentGapRanges")
                and not quality_gate(quality)[0]
                and bool(turbo_model)
                and turbo_model != route["model"]
            )
            if needs_turbo_followup:
                turbo_issues = _automated_review_issues(quality)
                turbo_context = _automated_review_context(script, turbo_issues, quality=quality)
                turbo_scope = _review_scope_seconds(turbo_context, duration)
                turbo_context["requirePhysicalClip"] = turbo_scope < duration
                turbo_budget = _quality_call_budget(
                    row, duration, turbo_scope, final_usage, turbo_model
                )
                review_metadata["turboProfitGuard"] = turbo_budget
                quality["turboProfitGuard"] = turbo_budget
                if turbo_budget["allowed"]:
                    mark_task_stage(
                        row["id"], status="running", stage="reviewing", progress_percent=80,
                        message="Lite 定向修复后仍有质量阻断，正在进行一次 Turbo 复核",
                    )
                    review_metadata.update({
                        "reviewModel": turbo_model,
                        "attemptCount": review_metadata["attemptCount"] + 1,
                        "reviewScope": turbo_context["scope"],
                        "triggeringIssues": turbo_issues,
                    })
                    try:
                        turbo_upgrade_used = True
                        turbo_script, turbo_usage = await _run_model_call(
                            recognize,
                            path,
                            row["title"],
                            duration,
                            evidence,
                            turbo_model,
                            review_context=turbo_context,
                            prepared_video=prepared_video,
                        )
                        final_usage = _merge_usage(final_usage, turbo_usage)
                        turbo_route = {
                            **route,
                            "model": turbo_model,
                            "band": "turbo_review",
                            "reasons": [*route["reasons"], "lite_review_failed_turbo_review"],
                        }
                        turbo_script = normalize_script(turbo_script, row["title"])
                        turbo_quality, _turbo_approved, _turbo_blocking = _evaluate_quality(
                            turbo_script, provider, evidence, turbo_route
                        )
                        regression = _review_acceptance_reason(quality, turbo_quality, script, turbo_script)
                        review_metadata["accepted"] = regression is None
                        if regression:
                            review_metadata["retainedDraftReason"] = regression
                            review_metadata["unresolvedIssues"] = turbo_issues
                        else:
                            unresolved = _automated_review_issues(turbo_quality)
                            unresolved_ids = {_issue_identity(issue) for issue in unresolved}
                            review_metadata["resolvedIssues"] = [
                                issue for issue in turbo_issues
                                if _issue_identity(issue) not in unresolved_ids
                            ]
                            review_metadata["unresolvedIssues"] = unresolved
                            if "contentRepair" in quality:
                                turbo_quality["contentRepair"] = quality["contentRepair"]
                            script = turbo_script
                            quality = turbo_quality
                            final_model = turbo_model
                    except ArkError as turbo_exc:
                        final_usage = _merge_usage(final_usage, getattr(turbo_exc, "usage", {}))
                        review_metadata["turboReviewError"] = safe_error_text(turbo_exc)
                        logger.warning(
                            "provider_review_failed provider=%s task_id=%s model=%s error=%s",
                            provider, row["id"], turbo_model, safe_error_text(turbo_exc),
                        )
                else:
                    review_metadata["skippedReason"] = "minimum_margin_would_be_breached"

            # If the one permitted Turbo upgrade leaves a P0 issue, spend at
            # most one final Lite call on those
            # issue ranges. This preserves Lite dominance and is cheaper and
            # faster than replaying either the whole task or another Turbo.
            needs_final_lite_cleanup = (
                not is_isolated
                and route.get("mode") == "lite_first"
                and turbo_upgrade_used
                and not quality.get("contentGapRanges")
                and not quality_gate(quality)[0]
                and bool(initial_model)
                and not _is_turbo_model(initial_model)
                and not post_turbo_lite_used
            )
            if needs_final_lite_cleanup:
                cleanup_issues = _automated_review_issues(quality)
                cleanup_context = _automated_review_context(script, cleanup_issues, quality=quality)
                cleanup_scope = _review_scope_seconds(cleanup_context, duration)
                cleanup_context["requirePhysicalClip"] = cleanup_scope < duration
                cleanup_budget = _quality_call_budget(
                    row, duration, cleanup_scope, final_usage, initial_model
                )
                review_metadata["finalLiteProfitGuard"] = cleanup_budget
                quality["finalLiteProfitGuard"] = cleanup_budget
                if cleanup_budget["allowed"]:
                    mark_task_stage(
                        row["id"], status="running", stage="repairing", progress_percent=84,
                        message="Turbo 修复后仍有局部质量阻断，正在进行最后一次 Lite 清理",
                    )
                    review_metadata.update({
                        "finalCleanupModel": initial_model,
                        "attemptCount": review_metadata["attemptCount"] + 1,
                        "reviewScope": cleanup_context["scope"],
                        "triggeringIssues": cleanup_issues,
                    })
                    try:
                        post_turbo_lite_used = True
                        cleanup_script, cleanup_usage = await _run_model_call(
                            recognize,
                            path,
                            row["title"],
                            duration,
                            evidence,
                            initial_model,
                            review_context=cleanup_context,
                            prepared_video=prepared_video,
                        )
                        final_usage = _merge_usage(final_usage, cleanup_usage)
                        cleanup_route = {
                            **route,
                            "model": initial_model,
                            "band": "lite_final_cleanup",
                            "reasons": [*route["reasons"], "turbo_review_failed_lite_cleanup"],
                        }
                        cleanup_script = normalize_script(cleanup_script, row["title"])
                        cleanup_quality, _cleanup_approved, _cleanup_blocking = _evaluate_quality(
                            cleanup_script, provider, evidence, cleanup_route
                        )
                        regression = _review_acceptance_reason(quality, cleanup_quality, script, cleanup_script)
                        review_metadata["finalCleanupAccepted"] = regression is None
                        if regression:
                            review_metadata["finalCleanupRetainedReason"] = regression
                            review_metadata["unresolvedIssues"] = cleanup_issues
                        else:
                            unresolved = _automated_review_issues(cleanup_quality)
                            unresolved_ids = {_issue_identity(issue) for issue in unresolved}
                            review_metadata["resolvedIssues"] = [
                                issue for issue in cleanup_issues
                                if _issue_identity(issue) not in unresolved_ids
                            ]
                            review_metadata["unresolvedIssues"] = unresolved
                            if "contentRepair" in quality:
                                cleanup_quality["contentRepair"] = quality["contentRepair"]
                            script = cleanup_script
                            quality = cleanup_quality
                            final_model = initial_model
                    except ArkError as cleanup_exc:
                        final_usage = _merge_usage(final_usage, getattr(cleanup_exc, "usage", {}))
                        review_metadata["finalCleanupError"] = safe_error_text(cleanup_exc)
                        logger.warning(
                            "provider_review_failed provider=%s task_id=%s model=%s error=%s",
                            provider, row["id"], initial_model, safe_error_text(cleanup_exc),
                        )
                else:
                    review_metadata["finalCleanupSkippedReason"] = "minimum_margin_would_be_breached"

            # A no-op/error must not send the same wide clip through another
            # generic review. Listen to at most two physical, local windows.
            if (not is_isolated and not quality_gate(quality)[0] and not quality.get("contentGapRanges")
                    and (review_metadata.get("retainedDraftReason") in {"no_effective_change", "no_quality_progress"}
                         or review_metadata.get("reviewError"))
                    and route.get("mode") not in {"lite", "lite_only"}):
                script, quality, final_usage, focused = await _focused_dialogue_review(
                    row, path, duration, script, quality, evidence, route, final_usage,
                    final_model, prepared_video, recognize,
                )
                review_metadata["focusedRecovery"] = focused
                review_metadata["attemptCount"] += sum(bool(attempt.get("called")) for attempt in focused)
                review_metadata["unresolvedIssues"] = _automated_review_issues(quality)
                if any(attempt.get("accepted") for attempt in focused):
                    review_metadata["accepted"] = True
            review_metadata["qualityGatePassed"] = quality_gate(quality)[0]
            quality["automatedReview"] = review_metadata
            quality["providerUsage"] = final_usage
            return script, quality, {**final_usage, "provider": provider, "model": final_model}, evidence
    elif is_isolated:
        raise prepare_error or ArkError({"glm": "智谱", "qwen": "千问"}[provider] + "视频准备未完成", provider_code=provider + "_configuration")
    elif ARK_API_KEYS and prepare_error is not None:
        logger.warning(
            "provider_failed provider=ark operation=prepare task_id=%s error=%s",
            row["id"],
            safe_error_text(prepare_error),
        )
        if not ARK_FALLBACK_ON_ERROR or not OPENAI_API_KEY:
            raise prepare_error
    elif not OPENAI_API_KEY:
        raise ArkError("未配置方舟或 OpenAI API Key，任务无法进行真实视频识别")

    transcript = transcript_from_evidence(evidence)
    try:
        if not transcript:
            transcript = await asyncio.to_thread(openai_transcribe, path)
        script = await _run_model_call(openai_script, row["title"], duration, transcript, evidence)
    except Exception as exc:
        logger.warning("provider_failed provider=openai task_id=%s error=%s", row["id"], safe_error_text(exc))
        raise ArkError("OpenAI 备用识别失败，未生成未经证实的剧本") from exc
    if not script:
        raise ArkError("OpenAI 未返回可用剧本，已保留原始视频和已有版本。", provider_code="empty_screenplay")
    provider = "openai"
    script = normalize_script(script, row["title"])
    quality, _approved, _blocking = _evaluate_quality(script, provider, evidence, route)
    if ark_error:
        quality["warning"] = ark_fallback_message(ark_error)
        quality["warning"] += " 本次结果使用了 OpenAI 备用识别链路。"
    usage = {"input_tokens": None, "output_tokens": None, "total_tokens": None, "api_cost_rmb": 0}
    return script, quality, {
        **usage,
        "provider": provider,
        "model": OPENAI_TEXT_MODEL,
    }, evidence


def _refund_task_once(
    task_id: str,
    user_id: str,
    charged_minutes: int,
    *,
    connection: sqlite3.Connection | None = None,
) -> bool:
    """Refund a failed task exactly once, including the ledger entry."""
    def apply_refund(connection: sqlite3.Connection) -> bool:
        if not connection.in_transaction:
            connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM tasks WHERE id = ? AND user_id = ?", (task_id, user_id)
        ).fetchone()
        if not row:
            return True
        refund_points = max(0, int(row["credits_used"] or 0)) * task_rate(row)
        claimed = connection.execute(
            "UPDATE tasks SET credits_used = 0, updated_at = ? WHERE id = ? AND credits_used > 0",
            (now_iso(), task_id),
        ).rowcount
        if claimed != 1 or refund_points <= 0:
            return True
        user_row = connection.execute("SELECT credits FROM users WHERE id = ?", (user_id,)).fetchone()
        if not user_row:
            return True
        balance_after = round(float(user_row["credits"] or 0) + refund_points, 1)
        connection.execute("UPDATE users SET credits = ? WHERE id = ?", (balance_after, user_id))
        connection.execute(
            "INSERT INTO credit_ledger(user_id, amount, balance_after, entry_type, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, refund_points, balance_after, "refund", "task recognition failed", now_iso()),
        )
        return True

    if connection is not None:
        return apply_refund(connection)
    with db() as connection:
        return apply_refund(connection)


async def process_task(task_id: str) -> None:
    row = task_row(task_id)
    if not row:
        return
    # Old task fixtures and rows created before batch processing was added do
    # not necessarily expose this column.  Keep their completion and failure
    # paths compatible while treating them as standalone tasks.
    batch_id = row["batch_id"] if "batch_id" in row.keys() else None
    started = time.perf_counter()
    logger.info("task_start task_id=%s title=%s file=%s", task_id, row["title"], row["file_name"])
    try:
        mark_task_stage(task_id, status="running", stage="probing", progress_percent=12, message="正在读取视频信息")
        token = ark_task_id.set(task_id)
        try:
            script, quality, usage, evidence = await run_recognizer(task_row(task_id))
        finally:
            ark_task_id.reset(token)
        if not has_screenplay_body(script):
            # Stop before persistence. Failed rechecks use the existing snapshot
            # restore path; initial failures refund once without paid retries.
            raise ArkError("未生成可用剧本正文，已停止交付并保留原始视频和已有版本。", provider_code="empty_screenplay")
        task = task_row(task_id)
        source_language = _task_language(task, "source_language", "sourceLanguage")
        output_language = _task_language(task, "output_language", "outputLanguage")
        mark_task_stage(task_id, status="running", stage="exporting", progress_percent=91,
                        message="正在生成所选语言的交付剧本")
        translation_token = ark_task_id.set(task_id)
        try:
            delivery, translation_usage = await _run_model_call(
                translate_delivery, script, source_language, output_language,
            )
        except Exception as exc:
            prior_usage = usage if isinstance(usage, dict) else {}
            error_usage = getattr(exc, "usage", {})
            if not isinstance(error_usage, dict):
                error_usage = {}
            exc.usage = _merge_usage(prior_usage, error_usage)
            if isinstance(exc, ArkError) and not exc.provider_code.startswith("translation_"):
                exc.provider_code = "translation_provider_error"
            raise
        finally:
            ark_task_id.reset(translation_token)
        usage = _merge_usage(usage, {**translation_usage, "calls": []})
        quality["translation"] = {
            "sourceLanguage": source_language,
            "outputLanguage": output_language,
            "provider": translation_usage.get("provider"),
            "model": translation_usage.get("model"),
            "callCount": translation_usage.get("callCount", 0),
            "chunkCount": translation_usage.get("chunkCount", 0),
            "fieldCount": translation_usage.get("fieldCount", 0),
            "elapsedMs": translation_usage.get("elapsedMs", 0),
        }
        mark_task_stage(task_id, status="running", stage="exporting", progress_percent=94, message="正在生成可下载剧本")
        elapsed_ms = (time.perf_counter() - started) * 1000
        # Keep P0 findings visible without turning them into a download gate.
        approved, blocking = quality_gate(quality)
        quality["deliveryStatus"] = "downloadable" if approved else "downloadable_with_findings"
        quality["automaticQualityStatus"] = "passed" if approved else "review_required"
        quality["blockingIssues"] = blocking
        completed_recheck = has_pending_recheck(task_id)
        if completed_recheck:
            # The previous version remains in snapshot history, while the
            # completed candidate is published immediately like any other
            # generated screenplay.
            quality["recheck"] = {
                "previousVersionPreserved": True,
                "userApprovalRequired": False,
                "autoPublished": True,
            }
        final_message = "识别完成，剧本可下载" if approved else "识别完成，剧本可下载；请查看内容检查提示"
        update_task(
            task_id,
            status="finalizing" if batch_id else "done",
            stage="batch_finalizing" if batch_id else "done",
            progress_percent=98 if batch_id else 100,
            result_json=json.dumps(script, ensure_ascii=False),
            delivery_json=json.dumps(delivery, ensure_ascii=False),
            quality_json=json.dumps(quality, ensure_ascii=False),
            evidence_json=evidence_json(evidence),
            provider=usage.get("provider", "ark" if ARK_API_KEYS else "local-fallback"),
            model=usage.get("model", ARK_MODEL if ARK_API_KEYS else None),
            input_tokens=usage.get("input_tokens"),
            output_tokens=usage.get("output_tokens"),
            total_tokens=usage.get("total_tokens"),
            api_cost_rmb=usage.get("api_cost_rmb", 0),
            completed_at=None if batch_id else now_iso(),
        )
        if completed_recheck:
            with db() as connection:
                mark_recheck_resolved(connection, task_id, "approved")
        record_task_event(
            task_id,
            "stage" if batch_id else "completed" if approved else "completed_with_findings",
            "本集识别完成，正在统一批次人物名称" if batch_id else final_message,
            status="running" if batch_id else "done",
            stage="batch_finalizing" if batch_id else "done",
            progress_percent=98 if batch_id else 100,
            duration_ms=elapsed_ms,
        )
        if batch_id:
            try:
                await asyncio.to_thread(reconcile_batch_character_continuity, batch_id)
            except Exception as continuity_error:  # worker retries ready batches
                logger.warning(
                    "batch_character_continuity_failed batch_id=%s task_id=%s error=%s",
                    batch_id, task_id, safe_error_text(continuity_error),
                )
        await asyncio.to_thread(discard_local_proxy, task_id)
        logger.info(
            "task_done task_id=%s provider=%s duration_ms=%.1f scenes=%s",
            task_id,
            usage.get("provider", "unknown"),
            elapsed_ms,
            len(script.get("scenes") or []),
        )
    except Exception as exc:  # pragma: no cover - defensive boundary for background work
        failure_usage = getattr(exc, "usage", {})
        failure_quality = getattr(exc, "quality", {})
        failure_candidate = getattr(exc, "candidate", None)
        quality_failure = _is_quality_gate_failure(exc)
        review_required = quality_failure and isinstance(failure_candidate, dict) and has_screenplay_body(failure_candidate)
        attempts = int(row["attempts"] or 0) + 1
        if not quality_failure and attempts <= 2 and not _is_non_retryable_provider_error(exc):
            retry_status = update_task(
                task_id, status="queued", stage="queued", progress_percent=4, attempts=attempts,
                respect_batch_pause=bool(batch_id), error=f"第 {attempts} 次处理失败：{_task_error_message(exc)}",
            ) or "queued"
            record_task_event(task_id, "retry", "处理失败，等待重试", status=retry_status, stage=retry_status, progress_percent=4)
            logger.warning("task_retry_auto task_id=%s attempt=%s error=%s", task_id, attempts, safe_error_text(exc))
            return
        message = (
            f"自动质量检查未通过，候选稿已保存并开放下载；请查看内容检查提示：{_task_error_message(exc)}"
            if review_required else (
                f"自动质量门禁未通过：{_task_error_message(exc)}；没有可供复核的候选稿"
                if quality_failure else f"处理失败：{_task_error_message(exc)}"
            )
        )
        # Return the pre-charged minutes exactly once when a recognition fails.
        if has_pending_recheck(task_id):
            # A failed recheck must not replace or refund the already
            # delivered task. Restore the preserved version automatically.
            restored = restore_recheck_snapshot(
                task_id,
                resolution="failed_restored",
                allowed_statuses=("queued", "running", "review", "failed"),
            )
            if restored:
                record_task_event(
                    task_id,
                    "admin_recheck_failed_restored",
                    "复核重试失败，已自动恢复上次完成版本",
                    status="done",
                    stage="done",
                    progress_percent=100,
                    duration_ms=(time.perf_counter() - started) * 1000,
                )
                logger.error(
                    "task_recheck_failed_restored task_id=%s duration_ms=%.1f error=%s",
                    task_id,
                    (time.perf_counter() - started) * 1000,
                    safe_error_text(exc),
                )
                return
        charged = int(row["credits_used"] or 0)
        if not quality_failure and row["user_id"] and charged > 0:
            _refund_task_once(task_id, row["user_id"], charged)
        failure_accounting: dict[str, Any] = {}
        if isinstance(failure_usage, dict) and _usage_has_paid_call(failure_usage):
            failure_accounting = {
                "provider": failure_usage.get("provider", "ark" if ARK_API_KEYS else None),
                "model": failure_usage.get("model"),
                "input_tokens": failure_usage.get("input_tokens"),
                "output_tokens": failure_usage.get("output_tokens"),
                "total_tokens": failure_usage.get("total_tokens"),
                "api_cost_rmb": failure_usage.get("api_cost_rmb", 0),
            }
        if isinstance(failure_quality, dict) and failure_quality:
            failure_quality["providerUsage"] = failure_usage
            failure_quality["deliveryStatus"] = (
                "downloadable_with_findings" if review_required else "failed_quality_guard" if quality_failure else "failed"
            )
            if quality_failure:
                failure_quality["automatedResolution"] = {
                    "status": "downloadable_with_findings" if review_required else "quality_blocked",
                    "manualReview": False,
                    "qualityRefund": False,
                }
            failure_accounting["quality_json"] = json.dumps(failure_quality, ensure_ascii=False)
        if isinstance(failure_candidate, dict):
            failure_accounting["result_json"] = json.dumps(failure_candidate, ensure_ascii=False)
        waiting_for_batch = review_required and bool(batch_id)
        update_task(
            task_id,
            status="finalizing" if waiting_for_batch else "done" if review_required else "failed",
            stage="batch_finalizing" if waiting_for_batch else "done" if review_required else "quality_blocked" if quality_failure else "failed",
            progress_percent=98 if waiting_for_batch else 100,
            error=None if review_required else message,
            completed_at=None if waiting_for_batch else now_iso(),
            **failure_accounting,
        )
        record_task_event(
            task_id,
            "stage" if waiting_for_batch else "completed_with_findings" if review_required else "quality_blocked" if quality_failure else "failed",
            "本集识别完成，正在统一批次人物名称" if waiting_for_batch else message,
            status="running" if waiting_for_batch else "done" if review_required else "failed",
            stage="batch_finalizing" if waiting_for_batch else "done" if review_required else "quality_blocked" if quality_failure else "failed",
            progress_percent=98 if waiting_for_batch else 100,
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        if batch_id:
            try:
                await asyncio.to_thread(reconcile_batch_character_continuity, batch_id)
            except Exception as continuity_error:  # pragma: no cover - defensive persistence boundary
                logger.warning(
                    "batch_character_continuity_failed batch_id=%s task_id=%s error=%s",
                    batch_id,
                    task_id,
                    safe_error_text(continuity_error),
                )
        if review_required:
            logger.info("task_completed_with_findings task_id=%s duration_ms=%.1f blockers=%s", task_id,
                        (time.perf_counter() - started) * 1000,
                        len((failure_quality or {}).get("blockingIssues", [])))
        elif quality_failure:
            logger.warning("task_quality_blocked task_id=%s duration_ms=%.1f error=%s", task_id,
                           (time.perf_counter() - started) * 1000, message)
        else:
            logger.error("task_failed task_id=%s duration_ms=%.1f error=%s", task_id,
                         (time.perf_counter() - started) * 1000, message)
