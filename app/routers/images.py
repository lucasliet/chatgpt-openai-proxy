"""Rotas POST /v1/images/generations e /v1/images/edits — imagens pela assinatura ChatGPT.

O corpo é validado antes de qualquer chamada ao upstream e a resposta do
backend Codex (PNG em ``data[0].b64_json``) é repassada como veio. Não grava
telemetria: o backend de imagens não reporta ``usage`` de tokens.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from ..config import get_settings
from ..deps import require_user_credentials
from ..gateway_errors import GatewayError, gateway_error_response
from ..images import MAX_IMAGE_REQUEST_BYTES, generate_image, parse_image_request
from ..oauth import Credentials
from ..request_body import read_json_object

logger = logging.getLogger(__name__)

router = APIRouter()


async def _handle_image_request(
    request: Request, credentials: Credentials, edits: bool
) -> Response:
    try:
        body = await read_json_object(request, MAX_IMAGE_REQUEST_BYTES)
        image_request = parse_image_request(body, edits)
        upstream_body = await generate_image(
            get_settings().codex_base_url, credentials, image_request
        )
    except GatewayError as error:
        logger.warning("image request rejected (status=%s, code=%s)", error.status, error.code)
        return gateway_error_response(error)
    return Response(
        content=upstream_body,
        media_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/generations")
async def create_image(
    request: Request,
    credentials: Annotated[Credentials, Depends(require_user_credentials)],
) -> Response:
    return await _handle_image_request(request, credentials, edits=False)


@router.post("/edits")
async def edit_image(
    request: Request,
    credentials: Annotated[Credentials, Depends(require_user_credentials)],
) -> Response:
    return await _handle_image_request(request, credentials, edits=True)
