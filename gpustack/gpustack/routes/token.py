import logging
from datetime import timedelta
from decimal import Decimal
from typing import Optional, Annotated, Tuple
from fastapi.security import HTTPAuthorizationCredentials
from fastapi import APIRouter, Request, Response, Depends
from gpustack.api.exceptions import (
    NotFoundException,
    ForbiddenException,
    UnauthorizedException,
    BadRequestException,
)
from gpustack.billing.budgets import guard
from gpustack.billing.org_grants import (
    persist_authorized_org_grant,
    require_org_grant_request_id,
)
from gpustack.server.services import ModelRouteService, UserService
from gpustack.schemas.api_keys import ApiKey
from gpustack.schemas.users import User
from gpustack.schemas.models import AccessPolicyEnum
from gpustack.server.deps import SessionDep
from gpustack.api.auth import (
    api_key_header_auth,
    basic_auth,
    cookie_auth,
    bearer_auth,
    authenticate_gateway_asserted_identity,
    authenticate_request,
    credentials_exception,
    gateway_token_auth,
    inference_scope,
    is_policy_rejection,
    GATEWAY_ASSERTED_KEY_REF_HEADER,
    GATEWAY_DOWNSTREAM_CONN_HEADER,
)
from gpustack.security import JWTManager, AUTH_CACHE_HEADER, is_legacy_token_access_key
from gpustack.server.gateway_auth_reconciler import gateway_ref_indexable

logger = logging.getLogger(__name__)

router = APIRouter()


# DO NOT make these module-level singletons — see issue #5121. Raising the
# same instance repeatedly keeps every prior call-stack alive on the
# instance's ``__traceback__`` (the instance lives forever as a module
# attribute), retaining every ``frame.f_locals`` (Request, AsyncSession,
# user, api_key, ...) and burning ~30 KB per request. Always raise a freshly
# constructed instance instead.
def model_name_missing_exception() -> BadRequestException:
    return BadRequestException(
        message="Missing 'model' field",
        is_openai_exception=True,
    )


def model_not_found_exception() -> NotFoundException:
    return NotFoundException(
        message="Model not found",
        is_openai_exception=True,
    )


def _build_consumer(access_key: Optional[str], user: User) -> str:
    """The caller identity that travels upstream as ``X-Mse-Consumer``.

    Single definition on purpose: the gateway plugin rebuilds this string
    locally for PUBLIC routes, where it never calls this endpoint at all, and
    the two must agree byte for byte or access-log attribution and the
    rate-limit consumer dimension silently drift apart.

    Cookie/basic identities and deployment tokens have no public access key.
    Omit their internal marker so logs and rate limits identify them by user.
    """
    if is_legacy_token_access_key(access_key):
        return f"gpustack-{user.id}"
    return f"{access_key}.gpustack-{user.id}"


async def _resolve_caller(
    request: Request, session: SessionDep
) -> Tuple[Optional[User], Optional[ApiKey], str, bool]:
    """Who is calling, in the two shapes this endpoint now accepts.

    Form B first: the gateway verified the credential itself and asserts the
    identity, so there is nothing to authenticate here and the request carries
    no credential at all. Everything the gateway cannot verify locally arrives
    as form A, which is the original path, unchanged.

    Failing to identify the caller is not an error -- a PUBLIC route serves
    anonymous requests -- so the unauthenticated outcome is a None user with the
    ``'none'`` consumer, and the policy check downstream decides.

    Returns ``(user, api_key, consumer, identity_asserted)``.
    """
    user, api_key = await authenticate_gateway_asserted_identity(request, session)
    if user is not None:
        return (
            user,
            api_key,
            _build_consumer(getattr(api_key, "access_key", None), user),
            True,
        )

    cookie_token = await cookie_auth(request)
    x_api_key = await api_key_header_auth(request)
    try:
        user = await authenticate_request(
            request=request,
            basic_credentials=await basic_auth(request),
            bearer_token=await bearer_auth(request),
            x_api_key=x_api_key,
            cookie_token=cookie_token,
            session=session,
        )
    except UnauthorizedException as e:
        if is_policy_rejection(e):
            # A hook denied an authenticated request with a 401. Kept apart
            # from the anonymous fallback below: serving the request anyway
            # would turn a policy denial into anonymous success.
            raise
        logger.debug("Unauthenticated request to server token-auth endpoint")
        return None, None, "none", False
    except Exception as e:
        logger.error(f"Error during authentication: {e}")
        raise e
    api_key = getattr(request.state, "api_key", None)
    return (
        user,
        api_key,
        _build_consumer(getattr(api_key, "access_key", None), user),
        False,
    )


def _cached_consumer(
    jwt_manager: JWTManager,
    cached: str,
    model_name: str,
    request_conn: str,
    org_header: str = "",
) -> Optional[Tuple[str, Optional[int]]]:
    """只接受签名有效、模型匹配、组织 ID 合法且绑定到当前连接的标记。"""
    try:
        data = jwt_manager.decode_jwt_data(cached)
    except Exception:
        return None

    if not isinstance(data, dict) or data.get("org_header", "") != org_header:
        return None
    consumer = data.get("consumer")
    if data.get("model") != model_name or not isinstance(consumer, str):
        return None
    org_id = data.get("org_id")
    if org_id is not None and (not isinstance(org_id, int) or isinstance(org_id, bool)):
        return None
    marker_conn = data.get("conn")
    if marker_conn and marker_conn == request_conn:
        return consumer, org_id
    if not marker_conn:
        logger.debug(
            "Gateway auth-cache marker for consumer %r on model %r "
            "carries no connection binding; not honoured",
            consumer,
            model_name,
        )
    else:
        logger.info(
            "Gateway auth-cache marker for consumer %r on model %r "
            "presented on a different connection than it was minted "
            "on; not honoured",
            consumer,
            model_name,
        )
    return None


def _auth_cache_ttl(budget_ratio: Optional[Decimal]) -> int:
    """根据硬预算消耗比例计算网关认证缓存标记的有效期（秒）。"""
    if budget_ratio is None:
        return 300
    return 5 if budget_ratio >= 95 else 30


async def _try_cached_marker_auth(
    request: Request,
    session: SessionDep,
    jwt_manager: JWTManager,
    request_conn: str,
) -> Optional[Response]:
    """校验网关认证缓存标记并执行硬预算检查，命中时直接返回放行响应。"""
    cached = request.headers.get(AUTH_CACHE_HEADER)
    request_model = request.headers.get("x-higress-llm-model")
    if not cached or not request_model:
        return None
    identity = _cached_consumer(
        jwt_manager,
        cached,
        request_model,
        request_conn,
        request.headers.get("x-organization-id") or "",
    )
    if identity is None:
        return None
    consumer, org_id = identity
    gateway_token_auth(request)
    await guard.enforce_for_gateway_marker(
        session, request, consumer, request_model, owner_principal_id=org_id
    )
    return Response(status_code=200, headers={"X-Mse-Consumer": consumer})


@router.get("")
async def server_auth(
    request: Request,
    session: SessionDep,
):
    jwt_manager: JWTManager = request.app.state.jwt_manager
    request_conn = request.headers.get(GATEWAY_DOWNSTREAM_CONN_HEADER, "")
    cached_response = await _try_cached_marker_auth(
        request, session, jwt_manager, request_conn
    )
    if cached_response is not None:
        return cached_response

    user, api_key, consumer, identity_asserted = await _resolve_caller(request, session)

    if user is None:
        gateway_token_auth(request)

    model_name = request.headers.get("x-higress-llm-model")
    if model_name is None or model_name == "":
        logger.debug(
            "Missing x-higress-llm-model header for token authentication",
        )
        raise (
            credentials_exception() if user is None else model_name_missing_exception()
        )
    pair = await ModelRouteService(session=session).get_model_auth_info_by_name(
        model_name
    )
    if pair is None:
        raise credentials_exception() if user is None else model_not_found_exception()
    # ``pair[1]`` is the cluster registration token, no longer read here: see
    # the response headers below.
    policy = pair[0]

    if user is None and policy != AccessPolicyEnum.PUBLIC:
        logger.debug(
            f"Unauthenticated request to access model {model_name} with policy {policy}",
        )
        raise credentials_exception()

    if policy != AccessPolicyEnum.PUBLIC:
        # llm_scope will raise exception if the api key is not allowed to access llm.
        inference_scope(request, user)
        if not await UserService(session).model_allowed_for_user(
            model_name=model_name,
            user_id=user.id,
            api_key=api_key,
        ):
            raise ForbiddenException(
                message=f"Not allowed to access model {model_name}"
            )
    # No ``token`` claim: the upstream credential is held statically by
    # ai-proxy's ``apiTokens`` and no longer travels per request.
    #
    # ``conn`` binds this marker to the connection the plugin observed. It is
    # only consulted for a marker the plugin has to forward here -- an
    # unresolved caller's -- and it is the sole thing the verify path above adds
    # to the model check, so a marker leaked upstream cannot be replayed from
    # another connection. Empty when the plugin had no address to send; such a
    # marker simply never satisfies the verify path, matching the plugin's own
    # "no address, no marker" behaviour.
    # 解析消费归属组织并签名写入网关缓存标记，确保回退路径沿用同一组织预算。
    org_id = await guard.resolve_consumer_scope(session, request, user, api_key)
    budget_ratio = await guard.enforce_resource_request(
        session,
        request,
        model_name=model_name,
        owner_principal_id=org_id,
        user=user,
        api_key=api_key,
    )
    ttl = _auth_cache_ttl(budget_ratio)
    cache_token = jwt_manager.create_token(
        {
            "consumer": consumer,
            "model": model_name,
            "conn": request_conn,
            "org_id": org_id,
            "org_header": request.headers.get("x-organization-id") or "",
        },
        expires_delta=timedelta(seconds=ttl),
    )
    # Neither the upstream credential nor a cookie override travels here any
    # more. ai-proxy holds the credential statically in ``apiTokens``, and the
    # gateway plugin drops client cookies itself via
    # ``upstream_request.headers_to_remove`` -- it relays no response header it
    # was not told to, so both of these were being sent only to be discarded,
    # the first of them a cluster-wide credential on every authorization.
    headers = {
        "X-Mse-Consumer": consumer,
        AUTH_CACHE_HEADER: cache_token,
    }
    if (
        not identity_asserted
        and api_key is not None
        and api_key.id is not None
        and gateway_ref_indexable(api_key, user)
    ):
        # Form A only, and only for the gateway itself: it hands the plugin a
        # handle it can cache and later re-assert for a credential it cannot
        # verify locally. It must never reach the upstream model -- it would
        # land in the access log -- so it is deliberately absent from the
        # plugin's allowed_upstream_headers.
        #
        # Gated on the same predicate that decides the plugin's ``refs`` table,
        # because a ref the gateway cannot look up does active harm: it mints a
        # marker naming that ref, then rejects its own marker on the fallback
        # pass and falls back to a credential ai-proxy has already replaced.
        headers[GATEWAY_ASSERTED_KEY_REF_HEADER] = str(api_key.id)
    await _persist_gateway_consumer_grant(session, request, user, api_key, org_id)
    return Response(status_code=200, headers=headers)


async def _persist_gateway_consumer_grant(session, request, user, api_key, org_id):
    """仅可信网关可以为跨组织请求签发持久计量回执。"""
    if api_key is not None or user is None or org_id in (None, user.id):
        return
    request_id = require_org_grant_request_id(request.headers.get("x-request-id"))
    gateway_token_auth(request)
    await persist_authorized_org_grant(session, user.id, org_id, request_id)


async def worker_auth(
    request: Request,
    bearer_token: Annotated[
        Optional[HTTPAuthorizationCredentials], Depends(bearer_auth)
    ] = None,
    x_api_key: Annotated[Optional[str], Depends(api_key_header_auth)] = None,
):
    token: str = request.app.state.token
    registration_token = request.app.state.config.token
    model_name = request.headers.get("X-Higress-Llm-Model")
    if model_name is None:
        logger.warning("Missing X-Higress-Llm-Model header for token authentication")
        raise credentials_exception()
    token_value = (bearer_token.credentials if bearer_token else None) or x_api_key
    if token_value is None:
        raise credentials_exception()
    if token_value != token and token_value != registration_token:
        raise credentials_exception()
    return Response(
        status_code=200,
        headers={
            "X-Mse-Consumer": "gpustack-server",
        },
    )
