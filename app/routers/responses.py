"""Rota POST /v1/responses — passthrough da Responses API para o Codex.

O body é encaminhado ao backend e a resposta é relayada, em streaming SSE ou
JSON conforme ``stream``. O backend Codex só aceita ``stream: true``: no modo
não-streaming o proxy faz stream upstream e agrega o objeto ``response`` do
evento ``response.completed`` antes de responder.

A resposta leva a cota da assinatura nos headers ``x-codex-*``, que o Codex
mostra no ``/status``.
"""

import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlmodel import Session

from ..codex import Engine, UpstreamError
from ..codex_quota import codex_quota_headers
from ..converters.streams import aggregate_responses_events, format_sse
from ..database import get_session
from ..deps import AuthContext, require_api_key, require_user_credentials
from ..oauth import Credentials
from ..subscription import SubscriptionService
from ..telemetry import tracked_events
from .common import upstream_error_response

router = APIRouter()


@router.post("")
async def create_response(
    request: Request,
    auth: Annotated[AuthContext, Depends(require_api_key)],
    session: Annotated[Session, Depends(get_session)],
    credentials: Annotated[Credentials, Depends(require_user_credentials)],
):
    engine: Engine = request.app.state.engine
    payload: dict[str, Any] = await request.json()

    # A Responses API aceita ``input`` como string, mas a engine litellm
    # exige lista — normaliza para o formato de mensagem.
    if isinstance(payload.get("input"), str):
        payload["input"] = [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": payload["input"]}],
            }
        ]

    subscription: SubscriptionService = request.app.state.subscription
    read_quota = subscription.prefetch(auth.user, credentials)

    # Backend exige stream=true: não-streaming agrega via stream upstream.
    streaming = bool(payload.get("stream"))
    payload = {**payload, "stream": True}
    events = tracked_events(engine, credentials, payload, auth.user.id, auth.user.created_at)

    if streaming:
        # Os headers saem com o primeiro evento: dá tempo de a cota chegar e
        # permite devolver o status real quando o upstream recusa a chamada.
        try:
            first_event = await anext(events)
        except UpstreamError as error:
            return upstream_error_response(error)
        return StreamingResponse(
            _sse_relay(first_event, events),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                **codex_quota_headers(read_quota(), time.time()),
            },
        )

    try:
        body = await aggregate_responses_events(events)
    except UpstreamError as error:
        return upstream_error_response(error)
    if body is None:
        return upstream_error_response(
            UpstreamError(502, "stream encerrada sem response.completed")
        )
    return JSONResponse(body, headers=codex_quota_headers(read_quota(), time.time()))


async def _sse_relay(first_event: dict[str, Any], events: AsyncGenerator[dict[str, Any]]):
    async with aclosing(events):
        yield format_sse(first_event)
        async for event in events:
            yield format_sse(event)
