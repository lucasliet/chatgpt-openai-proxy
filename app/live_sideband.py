"""Relay WebSocket do sideband do GPT-Live (cliente ↔ ``{LIVE_SIDEBAND_BASE_URL}/live/{call_id}``).

A conexão com o upstream é aberta **antes** de aceitar o cliente: falhas
viram respostas HTTP (401/403/404/429/502/504) em vez de closes pós-upgrade.
O áudio WebRTC não passa por aqui; o relay copia mensagens texto/binárias nos
dois sentidos e propaga o close frame (incluindo o normal, código 1000).
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from starlette.websockets import WebSocket
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus

from .gateway_errors import GatewayError
from .live import LiveCallIds, build_live_headers, sideband_url
from .live_calls import LiveCall, LiveCallRegistry
from .oauth import Credentials

logger = logging.getLogger("chatgpt-proxy.live")

MAX_SIDEBAND_MESSAGE_BYTES = 1024 * 1024
SIDEBAND_HANDSHAKE_TIMEOUT_S = 10.0
SIDEBAND_JOIN_ATTEMPTS = 4
SIDEBAND_RETRY_BACKOFF_S = (0.1, 0.3, 0.8)
CLOSE_REASON_MAX_BYTES = 123
GOING_AWAY = 1001
NO_STATUS_RECEIVED = 1005
MESSAGE_TOO_BIG = 1009
INTERNAL_ERROR = 1011

# Erros detectados localmente pela biblioteca (protocolo, UTF-8, tamanho) antes de o par fechar.
_LOCAL_ERROR_CLOSE_CODES = {1002, 1007, 1009}
_STANDARD_CLOSE_CODES = {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014}


@dataclass(frozen=True)
class CloseFrame:
    """Código e motivo de close propagados de um lado para o outro."""

    code: int
    reason: str = ""


def clamp_close_reason(reason: str) -> str:
    """Trunca o motivo a 123 bytes UTF-8 (limite do frame de controle)."""
    return reason.encode("utf-8")[:CLOSE_REASON_MAX_BYTES].decode("utf-8", "ignore")


def sendable_close_frame(code: int | None, reason: str = "") -> CloseFrame:
    """Converte um close recebido em um frame que pode ser reenviado ao outro lado.

    Close sem código (1005) é encerramento normal; códigos reservados como 1006
    (queda sem close frame) viram 1011 para o outro lado não os ler como sucesso.
    """
    if code in _STANDARD_CLOSE_CODES or (code is not None and 3000 <= code <= 4999):
        return CloseFrame(code, clamp_close_reason(reason))
    if code is None or code == NO_STATUS_RECEIVED:
        return CloseFrame(1000)
    return CloseFrame(INTERNAL_ERROR, "connection closed abnormally")


def _sideband_error(response_status: int, body: bytes, retry_after: str | None) -> GatewayError:
    code = ""
    with contextlib.suppress(ValueError, UnicodeDecodeError):
        payload = json.loads(body.decode("utf-8"))
        if isinstance(payload, dict):
            error = payload.get("error")
            nested = error.get("code") if isinstance(error, dict) else None
            code = nested if isinstance(nested, str) else payload.get("code") or ""
            code = code if isinstance(code, str) else ""
    error_type, default_code = "upstream_error", "live_sideband_failed"
    if response_status == 401:
        error_type, default_code = "authentication_error", "provider_reauth_required"
    elif response_status == 403:
        error_type, default_code = "permission_error", "live_sideband_not_allowed"
    elif response_status == 404:
        default_code = "live_call_not_found"
    elif response_status == 429:
        error_type, default_code = "rate_limit_error", "rate_limit_exceeded"
    detail = f": {code}" if code else ""
    return GatewayError(
        response_status if 400 <= response_status < 600 else 502,
        f"GPT-Live sideband recusado ({response_status}): "
        f"upstream sideband refused the connection{detail}",
        error_type,
        code or default_code,
        {"Retry-After": retry_after} if retry_after else {},
    )


async def connect_upstream(
    base_url: str, call: LiveCall, credentials: Credentials | None
) -> ClientConnection:
    """Abre o sideband no upstream, repetindo enquanto a chamada ainda não é visível (404)."""
    ids: LiveCallIds = call.ids
    headers = build_live_headers(credentials, ids, call.attestation)
    target = sideband_url(base_url, call.call_id)
    last_error: Exception | None = None
    for attempt in range(SIDEBAND_JOIN_ATTEMPTS):
        try:
            return await connect(
                target,
                additional_headers=headers,
                max_size=MAX_SIDEBAND_MESSAGE_BYTES,
                open_timeout=SIDEBAND_HANDSHAKE_TIMEOUT_S,
            )
        except InvalidStatus as error:
            response = error.response
            gateway_error = _sideband_error(
                response.status_code, response.body or b"", response.headers.get("Retry-After")
            )
            if response.status_code != 404 or attempt + 1 == SIDEBAND_JOIN_ATTEMPTS:
                raise gateway_error from error
            last_error = error
        except TimeoutError as error:
            last_error = error
        except (InvalidHandshake, OSError) as error:
            last_error = error
        if attempt + 1 < SIDEBAND_JOIN_ATTEMPTS:
            await asyncio.sleep(SIDEBAND_RETRY_BACKOFF_S[min(attempt, 2)])

    if isinstance(last_error, TimeoutError):
        raise GatewayError(
            504,
            "Tempo esgotado ao conectar o sideband GPT-Live.",
            "upstream_error",
            "sideband_timeout",
        )
    logger.warning("gpt live sideband unreachable (%s)", type(last_error).__name__)
    raise GatewayError(
        502,
        "Falha ao conectar o sideband GPT-Live.",
        "upstream_error",
        "sideband_unreachable",
    )


async def _client_to_upstream(
    websocket: WebSocket, upstream: ClientConnection, registry: LiveCallRegistry, call_id: str
) -> CloseFrame:
    while True:
        message = await websocket.receive()
        if message["type"] == "websocket.disconnect":
            return sendable_close_frame(message.get("code"), message.get("reason") or "")
        payload = message.get("text")
        if payload is None:
            payload = message.get("bytes") or b""
        size = len(payload.encode("utf-8")) if isinstance(payload, str) else len(payload)
        if size > MAX_SIDEBAND_MESSAGE_BYTES:
            return CloseFrame(MESSAGE_TOO_BIG, "message too big")
        try:
            await upstream.send(payload)
        except ConnectionClosed as closed:
            return _frame_from_closed(closed)
        registry.touch(call_id)


async def _upstream_to_client(
    websocket: WebSocket, upstream: ClientConnection, registry: LiveCallRegistry, call_id: str
) -> CloseFrame:
    while True:
        try:
            payload = await upstream.recv()
        except ConnectionClosed as closed:
            return _frame_from_closed(closed)
        if isinstance(payload, str):
            await websocket.send_text(payload)
        else:
            await websocket.send_bytes(payload)
        registry.touch(call_id)


def _frame_from_closed(closed: ConnectionClosed) -> CloseFrame:
    if closed.rcvd is not None:
        return sendable_close_frame(closed.rcvd.code, closed.rcvd.reason)
    if closed.sent is not None and closed.sent.code in _LOCAL_ERROR_CLOSE_CODES:
        return sendable_close_frame(closed.sent.code, closed.sent.reason)
    return CloseFrame(INTERNAL_ERROR, "connection closed abnormally")


async def _close_quietly(websocket: WebSocket, frame: CloseFrame) -> None:
    with contextlib.suppress(Exception):
        await websocket.close(code=frame.code, reason=frame.reason)


async def _close_upstream_quietly(upstream: ClientConnection, frame: CloseFrame) -> None:
    with contextlib.suppress(Exception):
        await upstream.close(code=frame.code, reason=frame.reason)


async def relay_sideband(
    websocket: WebSocket,
    upstream: ClientConnection,
    call: LiveCall,
    registry: LiveCallRegistry,
    stop_when: Coroutine[Any, Any, None] | None = None,
) -> None:
    """Copia mensagens nos dois sentidos até um lado fechar, a chamada ser encerrada
    ou ``stop_when`` terminar (ex.: API key revogada)."""
    from_client = asyncio.create_task(
        _client_to_upstream(websocket, upstream, registry, call.call_id)
    )
    from_upstream = asyncio.create_task(
        _upstream_to_client(websocket, upstream, registry, call.call_id)
    )
    call_closed = asyncio.create_task(call.closed.wait())
    stop_task = asyncio.create_task(stop_when) if stop_when is not None else None
    stoppers = {call_closed, *([stop_task] if stop_task else [])}
    tasks = {from_client, from_upstream, *stoppers}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    if from_client in done and not from_client.cancelled() and from_client.exception() is None:
        frame = from_client.result()
        await _close_upstream_quietly(upstream, frame)
        await _close_quietly(websocket, frame)
    elif (
        from_upstream in done
        and not from_upstream.cancelled()
        and from_upstream.exception() is None
    ):
        frame = from_upstream.result()
        await _close_quietly(websocket, frame)
        await _close_upstream_quietly(upstream, frame)
    else:
        frame = CloseFrame(GOING_AWAY if done & stoppers else INTERNAL_ERROR, "relay closed")
        await _close_quietly(websocket, frame)
        await _close_upstream_quietly(upstream, frame)
