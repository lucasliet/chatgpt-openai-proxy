"""Rotas do GPT-Live pela assinatura ChatGPT.

- ``POST /v1/realtime/calls``: cria a chamada WebRTC nativa (SDP offer → answer).
- ``GET /v1/realtime/sideband/{call_id}`` (WebSocket): relay do canal de controle.

O sideband só aceita a API key que criou a chamada e exige a mesma instância
que a criou (o estado é em memória).
"""

import asyncio
import logging
from datetime import datetime
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from ..config import get_settings
from ..credentials import get_valid_user_credentials
from ..database import get_engine
from ..deps import AuthContext, authenticate_api_key, require_api_key, require_user_credentials
from ..gateway_errors import GatewayError, gateway_error_response, validation_error
from ..live import LiveCallIds, LiveCallResult, create_live_call, validate_call_id
from ..live_calls import LiveCall, LiveCallRegistry
from ..live_sideband import connect_upstream, relay_sideband
from ..models import ApiKey
from ..oauth import Credentials
from ..request_body import read_json_object

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_LIVE_CALL_BODY_BYTES = 256 * 1024
KEY_REVOCATION_CHECK_INTERVAL_S = 60.0


async def _await_creation(
    registry: LiveCallRegistry,
    session_id: str,
    task: "asyncio.Task[LiveCallResult]",
    user_id: int,
    user_created_at: datetime,
) -> LiveCallResult:
    """Aguarda a criação sem propagar o cancelamento disparado pela exclusão da conta."""
    registry.track_create(session_id, task)
    try:
        await asyncio.wait({task})
    except asyncio.CancelledError:
        task.cancel()
        raise
    if task.cancelled():
        raise registry.block_error(user_id, user_created_at) or GatewayError(
            409,
            "A criação da chamada GPT-Live foi cancelada.",
            "invalid_request_error",
            "live_call_cancelled",
        )
    return task.result()


@router.post("/calls")
async def create_realtime_call(
    request: Request,
    auth: Annotated[AuthContext, Depends(require_api_key)],
    credentials: Annotated[Credentials, Depends(require_user_credentials)],
) -> Response:
    registry: LiveCallRegistry = request.app.state.live_calls
    user_id, user_created_at = auth.user.id, auth.user.created_at
    session_id: str | None = None
    try:
        body = await read_json_object(request, MAX_LIVE_CALL_BODY_BYTES)
        session = body.get("session")
        if "session" in body and not isinstance(session, dict):
            raise validation_error("invalid_session", "session deve ser um objeto JSON.")
        voice_session_id = request.headers.get("Voice-Session-ID", "").strip()
        attestation = request.headers.get("X-Oai-Attestation", "").strip()

        ids = LiveCallIds.generate(voice_session_id)
        session_id = ids.session_id
        registry.begin_create(ids.session_id, user_id, user_created_at)
        task = asyncio.create_task(
            create_live_call(
                get_settings().codex_base_url,
                credentials,
                body.get("sdp"),
                session,
                ids,
                attestation,
            )
        )
        result = await _await_creation(registry, ids.session_id, task, user_id, user_created_at)
        call = LiveCall(
            call_id=result.call_id,
            user_id=user_id,
            api_key_id=auth.api_key.id,
            ids=result.ids,
            attestation=attestation,
        )
        if (blocked := registry.complete_create(call, user_created_at)) is not None:
            raise blocked
    except GatewayError as error:
        if session_id is not None:
            registry.fail_create(session_id)
        logger.warning("live call rejected (status=%s, code=%s)", error.status, error.code)
        return gateway_error_response(error)
    except BaseException:
        if session_id is not None:
            registry.fail_create(session_id)
        raise

    root_path = request.scope.get("root_path", "")
    call_path = quote(result.call_id, safe="")
    headers = {
        "Cache-Control": "no-store",
        "Location": f"{root_path}/v1/realtime/calls/{call_path}",
        "X-Sideband-Path": f"{root_path}/v1/realtime/sideband/{call_path}",
        "X-Realtime-Call-ID": result.call_id,
        "X-Session-ID": result.ids.session_id,
        "Session-ID": result.ids.session_id,
        "Thread-ID": result.ids.thread_id,
    }
    if result.ids.voice_session_id:
        headers["Voice-Session-ID"] = result.ids.voice_session_id
    return Response(
        content=result.sdp, status_code=201, media_type="application/sdp", headers=headers
    )


async def _deny(websocket: WebSocket, error: GatewayError) -> None:
    """Recusa o handshake com resposta HTTP; fecha com 1008 se o servidor não suportar."""
    try:
        await websocket.send_denial_response(gateway_error_response(error))
    except RuntimeError:
        await websocket.close(code=1008)


def _http_error(error: HTTPException) -> GatewayError:
    detail = error.detail if isinstance(error.detail, dict) else {}
    info = detail.get("error", {}) if isinstance(detail.get("error"), dict) else {}
    return GatewayError(
        error.status_code,
        str(info.get("message", "Não autorizado.")),
        str(info.get("type", "authentication_error")),
        str(info.get("code", "invalid_api_key")),
    )


def _is_key_active(api_key_id: int) -> bool:
    with Session(get_engine()) as session:
        key = session.get(ApiKey, api_key_id)
        return key is not None and key.revoked_at is None


async def _wait_for_key_revocation(api_key_id: int) -> None:
    """Termina quando a API key da chamada deixa de existir ou é revogada.

    A consulta roda em thread para não bloquear o event loop. Falha transitória
    do banco não derruba a chamada: a verificação é repetida no próximo ciclo.
    """
    while True:
        await asyncio.sleep(KEY_REVOCATION_CHECK_INTERVAL_S)
        try:
            if not await asyncio.to_thread(_is_key_active, api_key_id):
                return
        except SQLAlchemyError:
            logger.warning("live key revocation check failed; retrying next cycle")


async def _authenticate_sideband(
    websocket: WebSocket, call_id: str, registry: LiveCallRegistry
) -> tuple[LiveCall, Credentials, Any]:
    validate_call_id(call_id)
    with Session(get_engine()) as session:
        try:
            auth = authenticate_api_key(websocket.headers.get("authorization"), session)
        except HTTPException as error:
            raise _http_error(error) from error
        call = registry.authorize(call_id, auth.user.id, auth.api_key.id)
        user_created_at = auth.user.created_at
        registry.activate_sideband(call_id, user_created_at)
        try:
            credentials = await get_valid_user_credentials(session, auth.user, get_settings())
        except BaseException:
            registry.deactivate_sideband(call_id)
            raise
    if credentials is None:
        registry.deactivate_sideband(call_id)
        raise GatewayError(
            401,
            "Sua conta não tem credencial ChatGPT válida. Acesse /login para reconectar.",
            "authentication_error",
            "no_credentials",
        )
    return call, credentials, user_created_at


@router.websocket("/sideband/{call_id}")
async def realtime_sideband(websocket: WebSocket, call_id: str) -> None:
    registry: LiveCallRegistry = websocket.app.state.live_calls
    try:
        call, credentials, _ = await _authenticate_sideband(websocket, call_id, registry)
    except GatewayError as error:
        if error.code == "invalid_live_call_id":
            error = GatewayError(
                404,
                "Chamada GPT-Live não encontrada.",
                "invalid_request_error",
                "live_call_not_found",
            )
        await _deny(websocket, error)
        return

    try:
        upstream = await connect_upstream(get_settings().live_sideband_base_url, call, credentials)
    except GatewayError as error:
        logger.warning(
            "live sideband connect failed (status=%s, code=%s)", error.status, error.code
        )
        registry.deactivate_sideband(call.call_id)
        await _deny(websocket, error)
        return
    except BaseException:
        registry.deactivate_sideband(call.call_id)
        raise

    try:
        await websocket.accept()
        await relay_sideband(
            websocket,
            upstream,
            call,
            registry,
            stop_when=_wait_for_key_revocation(call.api_key_id),
        )
    finally:
        registry.remove(call.call_id)
        await upstream.close()
