"""Creation-only SSE support; shares production admission controls unchanged."""
from __future__ import annotations
from typing import Any
from . import providers as p
from .errors import ArkError, ArkAcceptedResponseError

def ark_stream_response(payload: dict[str, Any], api_key: str) -> Any:
    """Hold a shared generation slot through SSE AND stored-response recovery."""
    # Full-video requests need the conservative global input reservation. Text
    # only callers can provide a smaller measured estimate. Strip this private
    # field before sending the request to Ark.
    provider_payload = dict(payload)
    requested_reservation = provider_payload.pop("_jbb_token_reservation", None)
    default_reservation = p.ARK_INPUT_TOKEN_RESERVE + int(
        provider_payload.get("max_output_tokens") or p.ARK_MAX_OUTPUT_TOKENS
    )
    token_reservation = (
        max(1, int(requested_reservation))
        if isinstance(requested_reservation, (int, float))
        else default_reservation
    )
    scope = p._ark_quota_scope(api_key)
    queued = p.time.perf_counter()
    with (p._ark_generation_semaphore, p._ark_key_generation_semaphore(api_key),
          p.capacity("ark-generation", p.SHARED_MODEL_CONCURRENCY)):
        queue_ms = (p.time.perf_counter() - queued) * 1000
        started = p.time.perf_counter()
        reservation = p.provider_budget.reserve(
            scope, rpm=p.ARK_QUOTA_RPM, tpm=p.ARK_QUOTA_TPM,
            tokens=token_reservation,
            lifetime=p.ARK_RESPONSE_TIMEOUT_SECONDS + p.ARK_RESPONSE_POLL_TIMEOUT_SECONDS + 120,
        )
        p.logger.info("provider_step provider=ark operation=generation_admission task_id=%s model=%s queue_ms=%.1f quota_wait_ms=%.1f reserved_tokens=%s",
                    p.ark_task_id.get(), provider_payload.get("model"), queue_ms,
                    (p.time.perf_counter() - started) * 1000, token_reservation)
        usage = None
        try:
            result = _ark_stream_response(provider_payload, api_key)
            usage = p.ark_usage(result).get("total_tokens")
            return result
        finally:
            p.provider_budget.finish(reservation, usage)


def _ark_stream_response(payload: dict[str, Any], api_key: str) -> Any:
    """Stream a response, recovering stored models by ID after disconnection."""
    request_payload = {"store": True, **payload, "stream": True}
    request = p.UrlRequest(
        f"{p.ARK_BASE_URL}/responses",
        data=p.json.dumps(request_payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    response_id = ""
    started = p.time.monotonic()
    disconnect = "eof"
    try:
        with p._ark_request_semaphore:
            with p.ark_urlopen(request, timeout=min(p.ARK_RESPONSE_TIMEOUT_SECONDS, p.ARK_STREAM_IDLE_TIMEOUT_SECONDS)) as response:
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        event = p.json.loads(data)
                    except ValueError:
                        continue
                    response_payload = event.get("response") if isinstance(event, dict) else None
                    if not isinstance(response_payload, dict):
                        continue
                    response_id = str(response_payload.get("id") or response_id)
                    event_type = str(event.get("type") or "")
                    status = str(response_payload.get("status") or "").lower()
                    if event_type == "response.completed" or status == "completed":
                        return response_payload
                    if (event_type in {"response.failed", "response.incomplete", "response.cancelled", "response.canceled"}
                            or status in {"failed", "incomplete", "cancelled", "canceled"}):
                        raise p._ark_incomplete_error(response_payload)
    except p.HTTPError as exc:
        raise p._ark_http_error(exc, api_key) from exc
    except (p.URLError, OSError, p.HTTPException) as exc:
        if not response_id:
            raise ArkError(
                f"方舟接口网络错误：{getattr(exc, 'reason', exc)}",
                provider_code="transient_network",
            ) from exc
        disconnect = type(exc).__name__
    if not response_id:
        raise ArkError("方舟流式响应结束但没有返回 response_id")
    if not request_payload["store"]:
        # DeepSeek does not support stored Responses. An accepted request cannot
        # be retrieved or safely submitted again after its stream is lost.
        raise ArkAcceptedResponseError("方舟生成连接中断，请稍后重试。",
                                       provider_code="ark_response_unstored_interrupted", unresolved=True)
    p.logger.warning("provider_step provider=ark operation=response_stream_recover task_id=%s response_id=%s stream_ms=%.1f reason=%s",
                   p.ark_task_id.get(), response_id, (p.time.monotonic() - started) * 1000, disconnect)
    try:
        return p._ark_poll_response(response_id, api_key)
    except ArkError as exc:
        p.logger.warning("provider_step provider=ark operation=response_recovery_failed task_id=%s response_id=%s total_ms=%.1f code=%s",
                       p.ark_task_id.get(), response_id, (p.time.monotonic() - started) * 1000, exc.provider_code)
        raise
