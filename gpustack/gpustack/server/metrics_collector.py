import asyncio
import logging
import time
from datetime import date, datetime, timezone, tzinfo
from typing import Dict, List, Optional, Set, Tuple

from pydantic import BaseModel, PrivateAttr
from sqlmodel import or_
from sqlmodel.ext.asyncio.session import AsyncSession

from gpustack import envs
from gpustack.api.tenant import _resolve_effective_org_role
from gpustack.billing.org_grants import (
    has_authorized_org_grant,
    has_persisted_org_grant,
    parse_strict_org_id,
)
from gpustack.schemas.api_keys import ApiKey
from gpustack.schemas.clusters import Cluster
from gpustack.schemas.model_provider import ModelProvider
from gpustack.schemas.model_routes import ModelRoute
from gpustack.schemas.model_usage import ModelUsage, OperationEnum
from gpustack.schemas.model_usage_details import ModelUsageDetails
from gpustack.schemas.models import Model, is_embedding_model, is_reranker_model
from gpustack.schemas.principals import (
    Principal,
    PrincipalType,
)
from gpustack.server.db import async_session
from gpustack.utils.rollup_tz import resolve_rollup_tz
from gpustack.utils.usage_snapshots import build_model_usage_snapshot

logger = logging.getLogger(__name__)

FLUSH_INTERVAL_SECONDS = 10

# Heuristics for partial-stream usage estimation. The proxy never applies
# these ratios itself — they kick in server-side only when an incomplete
# report leaves token fields blank. Tunable via env (see ``gpustack.envs``).

# Buffer to accumulate pushed gateway metrics: {key: ModelUsageMetrics}.
# Key format (see ``_make_buffer_key``):
#   "{model_id}.{provider_id}.{model}.{user_id}.{access_key}.{operation}.{date}"
# ``operation`` and ``date`` are part of the key so per-operation rollups
# stay separate and a stream that crosses midnight lands in the period
# it ends in (anchored on completed_at). ``date`` is computed in the
# configured rollup timezone (see ``_ROLLUP_TZ``), not UTC, so midnight here
# means local-calendar midnight.
gateway_metrics_buffer: Dict[str, "ModelUsageMetrics"] = {}
# Raw per-report metrics retained for ``model_usage_details`` audit rows.
# Unlike ``gateway_metrics_buffer``, entries are not aggregated.
gateway_details_buffer: List["ModelUsageMetrics"] = []
# Single lock guarding both rollup and details buffers; ingest writes
# them together, so they must be drained together too.
gateway_buffers_lock = asyncio.Lock()

# Throttle state for the "missing model_route_id" warning. A regressed
# gateway can emit many such rows per second; collapse to one warning per
# interval with the suppressed count so logs stay readable without losing
# the signal.
_MISSING_ROUTE_ID_WARN_INTERVAL_SECONDS = 60.0
_missing_route_id_last_warned_at: float = 0.0
_missing_route_id_suppressed: int = 0


class ModelUsageMetrics(BaseModel):
    model: str
    input_token: int = 0
    output_token: int = 0
    total_token: int = 0
    input_cached_token: int = 0
    request_count: int = 1
    # ``completed`` is True iff the canonical usage chunk was observed before
    # the stream ended. When False, token fields may be 0 (OpenAI/vLLM) or
    # partial (Anthropic message_start carries input_token early), so the
    # server falls back to estimation from the byte/chunk fields below.
    completed: bool = False
    output_chunk_count: int = 0
    request_content_bytes: int = 0
    # Wall-clock UnixMilli stamps captured at request entry and report
    # dispatch respectively. ``None`` means the report didn't carry one;
    # legacy payloads sending literal ``0`` are also treated as absent
    # downstream (see ``_unixmilli_to_naive_utc``).
    started_at: Optional[int] = None
    completed_at: Optional[int] = None
    # Milliseconds from request entry to the first response body chunk.
    # Streaming only -- the non-streaming path never sees intermediate
    # chunks -- so ``None`` is the ordinary case, not a degraded one. No
    # duration field beside it: the duration is the two stamps above.
    ttft_ms: Optional[int] = None
    # Envoy's ``x-request-id``, echoed to the caller by the gateway plugin so
    # there is an id to quote. Not unique per row: a fallback pass is an
    # internal redirect of one downstream request and reports twice.
    request_id: Optional[str] = None
    # The model's own id for the response (``chatcmpl-…`` / ``resp_…`` /
    # ``msg_…``), taken verbatim from the upstream body.
    upstream_response_id: Optional[str] = None
    user_id: Optional[int] = None
    model_id: Optional[int] = None
    model_route_id: Optional[int] = None
    model_route_name: Optional[str] = None
    # Captured at request time by middleware (request.state.model.cluster_id).
    # Carried on the metric so the historical cluster id survives even if the
    # model is deleted between request and flush.
    cluster_id: Optional[int] = None
    provider_id: Optional[int] = None
    provider_name: Optional[str] = None
    provider_type: Optional[str] = None
    access_key: Optional[str] = None
    # Inference operation type (chat_completion / embedding / rerank / ...).
    # None when the gateway report doesn't carry it; middleware-fed metrics
    # always populate it so per-operation rollups survive unification.
    operation: Optional[OperationEnum] = None
    # Tenant identifier sourced from the gateway's X-Organization-Id header
    # (configurable via the token-usage plugin's ``organizationIDHeader``).
    organization_id: Optional[str] = None
    _verified_consumer_org_id: Optional[int] = PrivateAttr(default=None)


# Width of the two reported-id columns, which ``AutoString`` renders as
# VARCHAR(255) on MySQL and OceanBase. Those two reject an over-long value
# rather than truncating it, and a rejected insert is not one lost row:
# ``flush_gateway_metrics`` re-buffers the whole batch on failure, so a single
# oversized value would fail every later flush too and usage would stop
# persisting for good. PostgreSQL and openGauss render TEXT and would take it,
# which is exactly what would make this show up on one deployment and not
# another.
_MAX_REPORTED_ID_CHARS = 255


def _bounded_reported_id(value: Optional[str], field: str) -> Optional[str]:
    """A reported id, or ``None`` if it could not be stored.

    ``upstream_response_id`` is copied verbatim out of a third-party response
    body and is bounded by nothing on the way here, so the length has to be
    checked rather than assumed.

    Dropped rather than truncated: both columns are already nullable with a
    documented absent case, and they exist to be looked up by. A truncated id
    is indistinguishable from a real one to whoever is doing the looking, so it
    would answer a question wrongly where absence answers it honestly.
    """
    if value is None or len(value) <= _MAX_REPORTED_ID_CHARS:
        return value
    logger.warning(
        "Gateway usage report carried a %s of %d characters, over the %d the "
        "column holds; storing it as absent.",
        field,
        len(value),
        _MAX_REPORTED_ID_CHARS,
    )
    return None


# ``ttft_ms`` is an ``Integer`` column, which is 32-bit on all four supported
# databases. Unlike the reported-id width above this is not a dialect
# difference -- every backend rejects an out-of-range value -- but the cost of
# letting one through is the same and then some: ``store_usage_metrics`` writes
# the daily ``ModelUsage`` rollups and the ``ModelUsageDetails`` audit rows
# under a single commit, so one unstorable TTFT takes the whole flush window's
# usage with it, and the re-buffering makes every later flush fail identically
# until the buffer cap evicts the row.
_TTFT_MS_UPPER_BOUND = 2**31


def _bounded_ttft_ms(value: Optional[int]) -> Optional[int]:
    """A reported TTFT, or ``None`` if it could not be stored.

    Negative values are refused alongside over-large ones. TTFT is a duration
    measured from request entry, so anything below zero is a clock that moved
    backwards rather than a measurement, and ``None`` already carries the
    "no TTFT observed" meaning that a nonsensical number could not.
    """
    if value is None or 0 <= value < _TTFT_MS_UPPER_BOUND:
        return value
    logger.warning(
        "Gateway usage report carried a ttft_ms of %d, outside the [0, %d) "
        "the column holds; storing it as absent.",
        value,
        _TTFT_MS_UPPER_BOUND,
    )
    return None


def _unixmilli_to_naive_utc(ms: Optional[int]) -> Optional[datetime]:
    """Convert a UnixMilli stamp to naive UTC, or None if absent / non-positive.

    Accepts ``None`` (current absence sentinel) and ``<= 0`` (legacy absence
    sentinel that some older gateway payloads still send) — both collapse to
    ``None``. The naive-UTC convention matches ``TimestampsMixin._datetime_func``
    and the ``UTCDateTime`` storage type, which both strip tzinfo.
    """
    if ms is None or ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).replace(tzinfo=None)


# Shared with the metered_usage read API so the daily token rollup and the
# GPU/storage views share one timezone (see ``gpustack.utils.rollup_tz``).
# Resolved once at import time; tests monkeypatch this attribute to pin a
# deterministic timezone independent of the host's ``TZ``.
_ROLLUP_TZ: tzinfo = resolve_rollup_tz()


def _resolve_metric_datetime(
    metric: ModelUsageMetrics,
) -> Tuple[date, datetime]:
    """Resolve (date, naive-UTC datetime) anchored on the metric's wall-clock.

    Prefers ``completed_at`` so a stream that crosses a calendar boundary
    lands in the period it ends in (per the proxy contract). Falls back to
    ``started_at`` and finally to server ``now`` if both are absent.

    The returned ``date`` is bucketed in ``_ROLLUP_TZ`` — **not** UTC — so a
    request completing at e.g. ``2026-05-27T16:30Z`` (= ``2026-05-28 00:30``
    in Asia/Shanghai) lands in the May-28 bucket instead of being attributed
    to the previous UTC day. The returned ``datetime`` stays naive UTC so
    downstream audit / lifecycle stamps keep matching ``UTCDateTime``.
    """
    dt = (
        _unixmilli_to_naive_utc(metric.completed_at)
        or _unixmilli_to_naive_utc(metric.started_at)
        or datetime.now(timezone.utc).replace(tzinfo=None)
    )
    bucket_date = dt.replace(tzinfo=timezone.utc).astimezone(_ROLLUP_TZ).date()
    return bucket_date, dt


def _unverified_org_request_id(metric):
    """阻止尚未验证的组织用量借用另一请求的回执。"""
    if (
        not metric.access_key
        and metric.organization_id
        and metric._verified_consumer_org_id is None
    ):
        return metric.request_id
    return None


def _make_buffer_key(metric: ModelUsageMetrics) -> str:
    # Include the completion-anchored date so streams that cross midnight
    # accumulate into the correct billing-period rollup instead of being
    # merged with the next day's traffic. ``organization_id`` is included
    # to match the DB upsert key in ``create_or_update_model_usage`` —
    # otherwise the same user calling from different Org contexts within
    # one flush window would merge in memory but split on write, losing
    # tokens.
    metric_date, _ = _resolve_metric_datetime(metric)
    operation = metric.operation.value if metric.operation else ""
    return ".".join(
        str(part or "")
        for part in [
            metric.model_id,
            metric.provider_id,
            metric.model,
            metric.user_id,
            metric.access_key,
            metric.organization_id,
            metric._verified_consumer_org_id,
            _unverified_org_request_id(metric),
            metric.model_route_id,
            metric.model_route_name,
            operation,
            metric_date.isoformat(),
        ]
    )


def _estimate_partial_usage(metric: ModelUsageMetrics) -> None:
    """Backfill input_token / output_token for incomplete reports in place.

    Only fills slots that are still empty so that legitimate partial values
    (e.g. Anthropic's early ``input_token``) survive untouched. Estimation
    is intentionally a server-side concern — the proxy never applies these
    ratios itself.
    """
    if metric.completed:
        return
    if metric.input_token <= 0 and metric.request_content_bytes > 0:
        metric.input_token = max(
            1,
            metric.request_content_bytes // envs.USAGE_ESTIMATED_BYTES_PER_INPUT_TOKEN,
        )
    if metric.output_token <= 0 and metric.output_chunk_count > 0:
        metric.output_token = (
            metric.output_chunk_count * envs.USAGE_ESTIMATED_TOKENS_PER_OUTPUT_CHUNK
        )
    estimated_total = metric.input_token + metric.output_token
    if metric.total_token < estimated_total:
        metric.total_token = estimated_total


def _resolve_usage_tokens(
    metric: ModelUsageMetrics, model: Optional[Model]
) -> tuple[int, int]:
    prompt_tokens = metric.input_token
    completion_tokens = metric.output_token
    if (
        model is not None
        and (is_reranker_model(model) or is_embedding_model(model))
        and metric.total_token > (prompt_tokens + completion_tokens)
    ):
        return metric.total_token - completion_tokens, completion_tokens
    return prompt_tokens, completion_tokens


async def accumulate_gateway_metrics(metrics: List[ModelUsageMetrics]):
    metrics = await _with_verified_metric_orgs(metrics)
    async with gateway_buffers_lock:
        # Product invariant: every inference request resolves to a route
        # (the gateway can't dispatch otherwise). A NULL model_route_id
        # means an ingest source regressed — the row will pollute the
        # "Untracked" bucket reserved for pre-upgrade legacy data. Tally
        # per-batch and surface via a throttled summary so a regressed
        # gateway doesn't flood logs.
        missing_route_id_count = 0
        missing_route_id_sample: Optional[ModelUsageMetrics] = None
        for metric in metrics:
            if metric.model_route_id is None:
                missing_route_id_count += 1
                if missing_route_id_sample is None:
                    missing_route_id_sample = metric
            # Backfill estimated tokens before either buffer sees the metric:
            # the rollup buffer aggregates by += and would otherwise lose the
            # per-row byte/chunk context needed for estimation later on.
            _estimate_partial_usage(metric)
            gateway_details_buffer.append(metric.model_copy())
            key = _make_buffer_key(metric)
            existing = gateway_metrics_buffer.get(key)
            if existing is None:
                gateway_metrics_buffer[key] = metric
            else:
                existing.input_token += metric.input_token
                existing.output_token += metric.output_token
                existing.total_token += metric.total_token
                existing.input_cached_token += metric.input_cached_token
                existing.request_count += metric.request_count
        _trim_details_buffer_locked()
        _maybe_warn_missing_route_id(missing_route_id_count, missing_route_id_sample)


def _trim_details_buffer_locked() -> None:
    """Cap ``gateway_details_buffer`` to bound memory under persistent flush
    failure.

    The flush failure path re-accumulates pending details so transient errors
    don't lose the audit trail, but persistent failures (DB down, schema
    drift, constraint violation) would let the buffer grow unbounded as new
    ingest piles on. Drop oldest entries past the cap and log once per
    overflow event so operators notice. Caller must hold
    ``gateway_buffers_lock``.
    """
    cap = envs.USAGE_DETAILS_BUFFER_MAX_SIZE
    overflow = len(gateway_details_buffer) - cap
    if overflow <= 0:
        return
    del gateway_details_buffer[:overflow]
    logger.warning(
        "gateway_details_buffer exceeded cap (%d); dropped %d oldest detail "
        "rows. Likely cause: persistent flush failure to model_usage_details.",
        cap,
        overflow,
    )


def _maybe_warn_missing_route_id(
    batch_missing: int, sample: Optional[ModelUsageMetrics]
) -> None:
    """Emit at most one 'missing model_route_id' warning per interval.

    Accumulates the suppressed count across batches and flushes it the next
    time the interval has elapsed, so a regressed gateway shows up as one
    log line per minute with the running total rather than thousands of
    near-identical lines. Caller must hold ``gateway_buffers_lock``.
    """
    global _missing_route_id_last_warned_at, _missing_route_id_suppressed
    if batch_missing <= 0:
        return
    _missing_route_id_suppressed += batch_missing
    now = time.monotonic()
    if now - _missing_route_id_last_warned_at < _MISSING_ROUTE_ID_WARN_INTERVAL_SECONDS:
        return
    total = _missing_route_id_suppressed
    _missing_route_id_last_warned_at = now
    _missing_route_id_suppressed = 0
    if sample is not None:
        logger.warning(
            "Gateway metrics missing model_route_id (%d in the last ~%ds); "
            "rows land in the Untracked bucket. Sample: model=%s user_id=%s "
            "access_key=%s",
            total,
            int(_MISSING_ROUTE_ID_WARN_INTERVAL_SECONDS),
            sample.model,
            sample.user_id,
            sample.access_key,
        )
    else:
        logger.warning(
            "Gateway metrics missing model_route_id (%d in the last ~%ds); "
            "rows land in the Untracked bucket.",
            total,
            int(_MISSING_ROUTE_ID_WARN_INTERVAL_SECONDS),
        )


async def flush_gateway_metrics():
    async with gateway_buffers_lock:
        if not gateway_metrics_buffer and not gateway_details_buffer:
            return
        pending_rollups = list(gateway_metrics_buffer.values())
        pending_details = list(gateway_details_buffer)
        gateway_metrics_buffer.clear()
        gateway_details_buffer.clear()

    try:
        await store_usage_metrics(pending_rollups, pending_details)
    except Exception as e:
        logger.error(f"Error flushing gateway metrics to DB: {e}")
        # Re-buffering raw details restores both buffers via the same
        # aggregation logic as the original ingest path.
        await accumulate_gateway_metrics(pending_details)


async def flush_gateway_metrics_to_db():
    while True:
        await asyncio.sleep(FLUSH_INTERVAL_SECONDS)
        try:
            await flush_gateway_metrics()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never let a flush error escape this loop -- an unhandled
            # exception propagates through the server's asyncio.gather and
            # crashes the whole process. Log and retry on the next tick.
            logger.exception("Error in gateway metrics flush loop")


async def create_or_update_model_usage(
    session: AsyncSession, metric: ModelUsage, auto_commit: bool = True
):
    current_usage = await ModelUsage.one_by_fields(
        session=session,
        fields={
            "model_id": metric.model_id,
            "user_id": metric.user_id,
            "provider_id": metric.provider_id,
            "provider_name": metric.provider_name,
            "provider_type": metric.provider_type,
            "model_name": metric.model_name,
            "model_route_id": metric.model_route_id,
            "access_key": metric.access_key,
            "operation": metric.operation,
            "consumer_principal_id": metric.consumer_principal_id,
            "date": metric.date,
        },
    )
    if current_usage is None:
        await metric.save(session=session, auto_commit=auto_commit)
    else:
        current_usage.prompt_token_count += metric.prompt_token_count
        current_usage.completion_token_count += metric.completion_token_count
        current_usage.prompt_cached_token_count += metric.prompt_cached_token_count
        current_usage.request_count += metric.request_count
        # Refresh route name snapshot to the latest non-NULL value so that
        # a mid-day rename converges to one consistent label per (route_id,
        # date) cell. A NULL incoming name means the route was deleted
        # between dispatch and flush — keep the existing snapshot rather
        # than wiping a still-meaningful audit label.
        if metric.model_route_name is not None:
            current_usage.model_route_name = metric.model_route_name
        await current_usage.save(session=session, auto_commit=auto_commit)


def _validate_usage_metric(
    metric: ModelUsageMetrics,
    models: Dict[int, Model],
    providers: Dict[int, ModelProvider],
    user_ids: Set[int],
    route_name_by_id: Dict[int, str],
    route_base_model_id_by_id: Dict[int, int],
) -> bool:
    if metric.model_id is None and metric.provider_id is None:
        logger.debug(
            f"Both model_id and provider_id are None for metric: {metric}, skipping."
        )
        return False
    if metric.model_id is not None:
        model = models.get(metric.model_id)
        if not model:
            logger.debug(f"Model ID {metric.model_id} not found in database.")
            return False
        if model.name != metric.model:
            # LoRA requests carry the LoRA route name (e.g. "base:adapter") in
            # `metric.model` since LoRA entries are expanded into ModelRoute
            # names by `lora_route_name_for` and there is no standalone Model
            # row. Accept the mismatch when model_route_id binds to a route
            # whose name == metric.model and whose created_model_id == base.
            route_id = metric.model_route_id
            if (
                route_id is None
                or route_name_by_id.get(route_id) != metric.model
                or route_base_model_id_by_id.get(route_id) != metric.model_id
            ):
                logger.debug(
                    f"Dropping usage metric: model={metric.model!r} does not "
                    f"match base model name {model.name!r} "
                    f"(model_id={metric.model_id}) and no matching LoRA route "
                    f"is bound (model_route_id={route_id})."
                )
                return False
    if metric.provider_id is not None:
        provider = providers.get(metric.provider_id)
        if not provider:
            logger.debug(f"Provider ID {metric.provider_id} not found in database.")
            return False
        if metric.model not in {m.name for m in provider.models}:
            logger.debug(
                f"Model name {metric.model} not found for provider ID "
                f"{metric.provider_id} in database."
            )
            return False
    if metric.user_id is not None and metric.user_id not in user_ids:
        logger.debug(f"User ID {metric.user_id} not found in database.")
        return False
    return True


def _usage_provider_snapshot(provider):
    """为没有本地模型的供应商请求保留供应主体快照。"""
    provider_type = getattr(getattr(provider, "config", None), "type", None)
    return {
        "provider_id": provider.id,
        "provider_name": provider.name,
        "provider_type": getattr(provider_type, "value", provider_type),
        "owner_principal_id": getattr(provider, "owner_principal_id", None),
    }


def _build_metric_snapshot(
    metric: ModelUsageMetrics,
    model_by_id: Dict[int, Model],
    provider_by_id: Dict[int, ModelProvider],
    user_by_id: Dict[int, Principal],
    api_key_by_access_key: Dict[str, ApiKey],
    cluster_names_by_id: Dict[int, str],
    route_name_by_id: Dict[int, str],
    route_owner_by_id: Dict[int, int],
    verified_consumer_id: Optional[int] = None,
) -> dict:
    user = user_by_id.get(metric.user_id)
    api_key = api_key_by_access_key.get(metric.access_key)
    model = model_by_id.get(metric.model_id)
    provider = provider_by_id.get(metric.provider_id)
    # Route name is resolved from the live table; falls back to None when
    # the route was deleted between dispatch and flush. The id is always
    # preserved verbatim so audit/breakdown can still attribute the row.
    model_route_id = metric.model_route_id
    model_route_name = metric.model_route_name or route_name_by_id.get(model_route_id)
    if model is None:
        snapshot = {
            "model_id": metric.model_id,
            "model_name": metric.model,
            "cluster_name": None,
        }
        if provider is not None:
            snapshot.update(_usage_provider_snapshot(provider))
        if user is not None:
            snapshot.update(
                {
                    "user_id": user.id,
                    "user_name": user.name,
                }
            )
        if api_key is not None:
            snapshot.update(
                {
                    "api_key_id": api_key.id,
                    "api_key_name": api_key.name,
                    "access_key": api_key.access_key,
                    "api_key_is_custom": api_key.is_custom,
                }
            )
            # A key with a non-NULL owner pins the consumer to that tenant
            # (an Org, or a user's own personal principal). An admin
            # "All"-mode key carries ``owner_principal_id = NULL``; leaving
            # the field unset lets the no-Org fallback below attribute the
            # usage to the caller's personal domain instead of writing a
            # NULL row.
            if api_key.owner_principal_id is not None:
                snapshot["consumer_principal_id"] = api_key.owner_principal_id
        if model_route_id is not None:
            snapshot["model_route_id"] = model_route_id
            snapshot["model_route_name"] = model_route_name
        # ``owner_principal_id`` is the tenant scope of the *consumed
        # resource*, not of the caller — the caller's principal is captured
        # separately as ``consumer_principal_id`` (from api_key.owner above).
        # So the fallback must NOT reuse api_key.owner here: that conflates
        # consumer with owner and only coincides under the same-Org rule.
        #
        # When the model was deleted before flush (provider also absent),
        # source the owner from the route, which has a non-NULL owner and
        # outlives the model. A provider-sourced owner (set above for MaaS
        # provider targets) is authoritative and must not be overwritten.
        if snapshot.get("owner_principal_id") is None and model_route_id is not None:
            route_owner = route_owner_by_id.get(model_route_id)
            if route_owner is not None:
                snapshot["owner_principal_id"] = route_owner
    else:
        snapshot = build_model_usage_snapshot(
            model,
            cluster_name=cluster_names_by_id.get(model.cluster_id),
            user=user,
            api_key=api_key,
            provider=provider,
            model_route_id=model_route_id,
            model_route_name=model_route_name,
        )
    snapshot.setdefault("user_id", metric.user_id)
    snapshot.setdefault("provider_id", metric.provider_id)
    snapshot.setdefault("provider_name", metric.provider_name)
    snapshot.setdefault("provider_type", metric.provider_type)
    snapshot.setdefault("access_key", metric.access_key)
    snapshot.setdefault("api_key_is_custom", None)
    consumer_id = _metric_consumer_fallback(user, api_key, verified_consumer_id)
    if consumer_id is not None:
        snapshot.setdefault("consumer_principal_id", consumer_id)
    return snapshot


def _metric_consumer_fallback(user, api_key, verified_consumer_id):
    """采用通过校验的无密钥归属，或将有效用户的消费归到个人域。"""
    if api_key is None and verified_consumer_id is not None:
        return verified_consumer_id
    if user is not None and user.kind == PrincipalType.USER:
        return user.id
    return None


def _metric_org_id(value) -> Optional[int]:
    """仅解析数据库整数列可表示的正组织 ID。"""
    return parse_strict_org_id(value)


async def _with_verified_metric_orgs(metrics):
    """取得独立的缓冲副本，并在入队前保留已验证的组织归属。"""
    copied = [metric.model_copy() for metric in metrics]
    pending = []
    for metric in copied:
        if metric.access_key or metric._verified_consumer_org_id is not None:
            continue
        org = _metric_org_id(metric.organization_id)
        if org is None or metric.user_id is None:
            continue
        if has_authorized_org_grant(metric.user_id, org, request_id=metric.request_id):
            metric._verified_consumer_org_id = org
        elif metric.request_id:
            pending.append((metric, org))
    if pending:
        async with async_session() as session:
            for metric, org in pending:
                if await has_persisted_org_grant(
                    session, metric.user_id, org, metric.request_id
                ):
                    metric._verified_consumer_org_id = org
    return copied


def _metric_org_key(metric):
    """区分已验证归属、原始组织声明和请求标识。"""
    return (
        metric.user_id,
        metric.organization_id,
        metric.request_id,
        metric._verified_consumer_org_id,
    )


async def _valid_metric_org(session, user, org, *, request_id=None, verified=False):
    """核对主体有效性，对已验证请求仅检查计量外键可用性。"""
    if (
        user is None
        or user.kind != PrincipalType.USER
        or not user.is_active
        or user.deleted_at is not None
    ):
        return False
    if org == user.id:
        return True
    principal = await Principal.one_by_id(session, org)
    if (
        principal is None
        or principal.kind != PrincipalType.ORG
        or principal.deleted_at is not None
    ):
        return False
    if (
        verified
        or has_authorized_org_grant(user.id, org, request_id=request_id)
        or await has_persisted_org_grant(session, user.id, org, request_id)
    ):
        return True
    return principal.is_active and (
        user.is_admin
        or await _resolve_effective_org_role(session, user.id, org) is not None
    )


async def _verified_metric_orgs(session, metrics, users, keys):
    """按请求复核无密钥消费归属，保留入队前已确认的组织。"""
    candidates = {
        _metric_org_key(m)
        for m in metrics
        if m.organization_id is not None and m.access_key not in keys
    }
    verified = {}
    for key in candidates:
        user_id, raw_org, request_id, verified_org = key
        org = verified_org if verified_org is not None else _metric_org_id(raw_org)
        if org is not None and await _valid_metric_org(
            session,
            users.get(user_id),
            org,
            request_id=request_id,
            verified=verified_org is not None,
        ):
            verified[key] = org
        else:
            logger.warning(
                "Ignoring unauthorized organization attribution for metric user %s",
                user_id,
            )
    return verified


async def _resolve_consumer_info_by_id(
    session, api_keys, verified_orgs, users
) -> Dict[int, tuple]:
    """``consumer_principal_id → (name, kind)`` for every consumer referenced by
    the batch.

    The consumer is the API-key owner Org, a personal USER-principal, or the
    cookie-auth ``X-Organization-Id`` header. Snapshotting the display name +
    kind onto ``ModelUsage`` lets the Organization breakdown keep the real name
    after a hard-delete and tag personal (USER) rows — parity with the other
    ``*_name`` denorms. ``name`` (slug) is used, NOT display_name, so the token
    and resource tabs stay consistent.
    """
    consumer_ids: set = {
        k.owner_principal_id for k in api_keys if k.owner_principal_id is not None
    }
    consumer_ids.update(verified_orgs.values())
    consumer_ids |= {u.id for u in users}
    if not consumer_ids:
        return {}
    consumer_principals = await Principal.all_by_fields(
        session=session,
        fields={},
        extra_conditions=[Principal.id.in_(consumer_ids)],
    )
    return {
        p.id: (p.name, p.kind.value if hasattr(p.kind, "value") else p.kind)
        for p in consumer_principals
    }


async def _load_usage_models(session, names, ids):
    """通过名称或 ID 查询本地模型，覆盖路由名不同于基础模型名的请求。"""
    conditions = []
    if names:
        conditions.append(Model.name.in_(names))
    if ids:
        conditions.append(Model.id.in_(ids))
    return await Model.all_by_fields(
        session=session,
        fields={},
        extra_conditions=[or_(*conditions)] if conditions else [],
    )


async def store_usage_metrics(
    metrics: List[ModelUsageMetrics],
    detail_metrics: Optional[List[ModelUsageMetrics]] = None,
):
    detail_metrics = list(detail_metrics or [])
    if not metrics and not detail_metrics:
        return

    all_metrics = list(metrics) + detail_metrics
    dedup_model_names = {m.model for m in all_metrics}
    dedup_model_ids = {m.model_id for m in all_metrics if m.model_id is not None}
    dedup_user_ids = {m.user_id for m in all_metrics if m.user_id is not None}
    dedup_access_keys = {m.access_key for m in all_metrics if m.access_key is not None}
    dedup_provider_ids = {
        m.provider_id for m in all_metrics if m.provider_id is not None
    }
    dedup_route_ids = {
        m.model_route_id for m in all_metrics if m.model_route_id is not None
    }
    async with async_session() as session:
        try:
            models = await _load_usage_models(
                session, dedup_model_names, dedup_model_ids
            )
            providers = await ModelProvider.all_by_fields(
                session=session,
                fields={},
                extra_conditions=(
                    [ModelProvider.id.in_(dedup_provider_ids)]
                    if dedup_provider_ids
                    else []
                ),
            )
            # Generic principal lookup — the caller of a model_usage
            # record can be a USER (human via login + API key) or a
            # SYSTEM principal (worker proxying inference). No kind
            # filter, no User-shape implication.
            users = await Principal.all_by_fields(
                session=session,
                fields={},
                extra_conditions=[Principal.id.in_(dedup_user_ids)],
            )
            api_keys = await ApiKey.all_by_fields(
                session=session,
                fields={},
                extra_conditions=(
                    [ApiKey.access_key.in_(dedup_access_keys)]
                    if dedup_access_keys
                    else []
                ),
            )
            route_name_by_id: Dict[int, str] = {}
            route_base_model_id_by_id: Dict[int, int] = {}
            route_owner_by_id: Dict[int, int] = {}
            if dedup_route_ids:
                routes = await ModelRoute.all_by_fields(
                    session=session,
                    fields={},
                    extra_conditions=[ModelRoute.id.in_(dedup_route_ids)],
                )
                route_name_by_id = {r.id: r.name for r in routes}
                route_base_model_id_by_id = {
                    r.id: r.created_model_id
                    for r in routes
                    if r.created_model_id is not None
                }
                route_owner_by_id = {
                    r.id: r.owner_principal_id
                    for r in routes
                    if r.owner_principal_id is not None
                }
            validated_user_ids = {u.id for u in users}
            user_by_id = {u.id: u for u in users}
            api_key_by_access_key = {k.access_key: k for k in api_keys}
            model_by_id = {m.id: m for m in models}
            cluster_ids = {m.cluster_id for m in models if m.cluster_id is not None}
            clusters = await Cluster.all_by_fields(
                session=session,
                fields={},
                extra_conditions=([Cluster.id.in_(cluster_ids)] if cluster_ids else []),
            )
            cluster_names_by_id = {c.id: c.name for c in clusters}
            provider_by_id = {p.id: p for p in providers}

            verified_orgs = await _verified_metric_orgs(
                session, all_metrics, user_by_id, api_key_by_access_key
            )
            consumer_info_by_id = await _resolve_consumer_info_by_id(
                session, api_keys, verified_orgs, users
            )

            for metric in metrics:
                if not _validate_usage_metric(
                    metric,
                    model_by_id,
                    provider_by_id,
                    validated_user_ids,
                    route_name_by_id,
                    route_base_model_id_by_id,
                ):
                    continue
                snapshot = _build_metric_snapshot(
                    metric,
                    model_by_id,
                    provider_by_id,
                    user_by_id,
                    api_key_by_access_key,
                    cluster_names_by_id,
                    route_name_by_id,
                    route_owner_by_id,
                    verified_orgs.get(_metric_org_key(metric)),
                )
                prompt_tokens, completion_tokens = _resolve_usage_tokens(
                    metric, model_by_id.get(metric.model_id)
                )
                metric_date, _ = _resolve_metric_datetime(metric)
                # Consumer display-name + kind snapshot (ModelUsage-only; kept
                # out of the shared snapshot so the detail table isn't touched).
                consumer_id = snapshot.get("consumer_principal_id")
                consumer_info = (
                    consumer_info_by_id.get(consumer_id)
                    if consumer_id is not None
                    else None
                )
                model_usage = ModelUsage(
                    date=metric_date,
                    prompt_token_count=prompt_tokens,
                    completion_token_count=completion_tokens,
                    prompt_cached_token_count=metric.input_cached_token,
                    request_count=metric.request_count,
                    operation=metric.operation,
                    consumer_name=consumer_info[0] if consumer_info else None,
                    consumer_principal_kind=(
                        consumer_info[1] if consumer_info else None
                    ),
                    **snapshot,
                )
                await create_or_update_model_usage(
                    session, model_usage, auto_commit=False
                )

            for metric in detail_metrics:
                if not _validate_usage_metric(
                    metric,
                    model_by_id,
                    provider_by_id,
                    validated_user_ids,
                    route_name_by_id,
                    route_base_model_id_by_id,
                ):
                    continue
                snapshot = _build_metric_snapshot(
                    metric,
                    model_by_id,
                    provider_by_id,
                    user_by_id,
                    api_key_by_access_key,
                    cluster_names_by_id,
                    route_name_by_id,
                    route_owner_by_id,
                    verified_orgs.get(_metric_org_key(metric)),
                )
                prompt_tokens, completion_tokens = _resolve_usage_tokens(
                    metric, model_by_id.get(metric.model_id)
                )
                # cluster_id only lives on the audit/details rows, not on
                # the dashboard rollup (ModelUsage). Prefer the metric's
                # own cluster_id (captured at request time, survives model
                # deletes); fall back to the live model only when the
                # ingest source didn't carry one (older gateway clients).
                cluster_id = metric.cluster_id
                if cluster_id is None:
                    cluster_id = getattr(
                        model_by_id.get(metric.model_id), "cluster_id", None
                    )
                metric_date, metric_dt = _resolve_metric_datetime(metric)
                started_dt = _unixmilli_to_naive_utc(metric.started_at)
                completed_dt = _unixmilli_to_naive_utc(metric.completed_at)
                session.add(
                    ModelUsageDetails(
                        date=metric_date,
                        cluster_id=cluster_id,
                        prompt_token_count=prompt_tokens,
                        completion_token_count=completion_tokens,
                        prompt_cached_token_count=metric.input_cached_token,
                        # Persist the completion flag so downstream billing
                        # can tell authoritative token counts from estimated
                        # ones, and gate per-request charges (image/tts/stt)
                        # on actual completion.
                        completed=metric.completed,
                        operation=metric.operation,
                        # Proxy-reported wall-clock — preserved as NULL when
                        # the report didn't carry it, so reconciliation jobs
                        # can tell estimated rows apart from authoritative
                        # ones.
                        started_at=started_dt,
                        completed_at=completed_dt,
                        # Per-request locating data, on the audit row only:
                        # a daily rollup covers many requests, so neither id
                        # nor a single TTFT would mean anything there. The
                        # server has nothing to add to a reported value or to
                        # check it against, so the only handling is the range
                        # bounds below.
                        ttft_ms=_bounded_ttft_ms(metric.ttft_ms),
                        request_id=_bounded_reported_id(
                            metric.request_id, "request_id"
                        ),
                        upstream_response_id=_bounded_reported_id(
                            metric.upstream_response_id, "upstream_response_id"
                        ),
                        # Audit timestamps still pinned to the request's
                        # wall-clock so the row's lifecycle stamps don't
                        # drift by the flush interval.
                        created_at=metric_dt,
                        updated_at=metric_dt,
                        **snapshot,
                    )
                )

            await session.commit()
        except Exception as e:
            logger.exception(f"Error storing gateway metrics: {e}")
            await session.rollback()
            # Propagate so flush_gateway_metrics can re-buffer the pending
            # records — without this, a transactional rollback silently
            # drops a flush window's worth of audit rows.
            raise
