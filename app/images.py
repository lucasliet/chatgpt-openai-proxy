"""Geração e edição de imagens pelo backend de imagens do Codex (assinatura ChatGPT).

Usa exclusivamente a credencial OAuth da conta: não há leitura de
``OPENAI_API_KEY`` nem fallback para a API paga. O backend ignora
``model``/``quality``/``size`` e escolhe modelo e qualidade; o proxy mantém os
campos no contrato e normaliza ``model`` para ``gpt-image-2``.
"""

import asyncio
import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from .gateway_errors import (
    GatewayError,
    redact_credential_secrets,
    require_usable_credentials,
    validation_error,
)
from .oauth import Credentials

IMAGE_MODEL_ID = "gpt-image-2"
IMAGE_GENERATION_TIMEOUT = 300.0
MAX_IMAGE_REFERENCES = 5
MAX_IMAGE_RESPONSE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_REQUEST_BYTES = 32 * 1024 * 1024
MAX_DATA_URL_HEADER_BYTES = 256
IMAGE_ERROR_BODY_BYTES = 4 * 1024
IMAGE_ERROR_PREVIEW_CHARS = 500
DEFAULT_IMAGE_QUALITY = "auto"
DEFAULT_IMAGE_SIZE = "auto"
BACKGROUNDS = ("opaque", "transparent")

_MODEL_ALIASES = {"", IMAGE_MODEL_ID, "gpt-image", f"chatgpt/{IMAGE_MODEL_ID}"}
_DATA_URL_HEADER = re.compile(
    r"data:image/[a-z0-9][a-z0-9.+_-]*(;[a-z0-9!#$%&'*+.^_`|~-]+=[a-z0-9!#$%&'*+.^_`|~-]+)*;base64",
    re.IGNORECASE,
)


@dataclass
class ImageRequest:
    """Requisição normalizada de geração/edição de imagem."""

    prompt: str
    quality: str = DEFAULT_IMAGE_QUALITY
    size: str = DEFAULT_IMAGE_SIZE
    background: str = "opaque"
    images: list[str] = field(default_factory=list)


def normalize_image_model_id(raw: str) -> str:
    """Aceita o ID canônico e aliases; qualquer outro modelo é recusado."""
    if raw.strip().lower() not in _MODEL_ALIASES:
        raise validation_error(
            "unsupported_image_model",
            f"Modelo {raw!r} não é suportado na geração de imagens. Use {IMAGE_MODEL_ID!r}.",
        )
    return IMAGE_MODEL_ID


def is_valid_image_data_url(url: Any) -> bool:
    """Valida ``data:image/...;base64,...`` estrito (RFC 2397/4648), sem URLs remotas."""
    if not isinstance(url, str) or not url.isascii():
        return False
    if any(ord(char) <= 0x20 or ord(char) == 0x7F for char in url):
        return False
    header, separator, data = url.partition(",")
    if not separator or not data or len(header) > MAX_DATA_URL_HEADER_BYTES:
        return False
    if not _DATA_URL_HEADER.fullmatch(header):
        return False
    try:
        decoded = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return False
    return bool(decoded) and base64.b64encode(decoded).decode("ascii") == data


def _optional_text_field(body: dict[str, Any], name: str, default: str) -> str:
    value = body.get(name)
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        raise validation_error(
            f"invalid_{name}", f"{name} deve ser uma string não vazia quando informado."
        )
    return value.strip()


def _parse_background(body: dict[str, Any]) -> str:
    value = body.get("background")
    if value is None:
        return "opaque"
    if not isinstance(value, str):
        raise validation_error("invalid_background", "background deve ser uma string.")
    normalized = value.strip().lower()
    if not normalized:
        return "opaque"
    if normalized not in BACKGROUNDS:
        raise validation_error(
            "invalid_background",
            f'background {value!r} não é suportado. Use "opaque" ou "transparent".',
        )
    return normalized


def _parse_reference_images(body: dict[str, Any]) -> list[str]:
    items = body.get("images")
    if not isinstance(items, list) or not items:
        raise validation_error(
            "missing_reference_images",
            "POST /v1/images/edits exige images com ao menos uma imagem de referência.",
        )
    if len(items) > MAX_IMAGE_REFERENCES:
        raise validation_error(
            "too_many_reference_images",
            f"images aceita no máximo {MAX_IMAGE_REFERENCES} imagens de referência.",
        )
    urls: list[str] = []
    for item in items:
        image_url = item.get("image_url") if isinstance(item, dict) else None
        if not is_valid_image_data_url(image_url):
            raise validation_error(
                "invalid_reference_image",
                "image_url deve ser um data URL de imagem válido (data:image/...;base64,...).",
            )
        urls.append(image_url)
    return urls


def parse_image_request(body: Any, edits: bool) -> ImageRequest:
    """Valida o corpo do cliente e devolve a requisição no contrato do Codex.

    Em edits ao menos uma imagem de referência é obrigatória; em generations,
    imagens são recusadas.
    """
    if not isinstance(body, dict):
        raise validation_error(
            "invalid_json", "Corpo da requisição deve ser um objeto JSON válido."
        )
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise validation_error(
            "invalid_prompt", "prompt é obrigatório e deve ser uma string não vazia."
        )

    model = body.get("model")
    if model is not None:
        if not isinstance(model, str):
            raise validation_error("invalid_model", "model deve ser uma string.")
        normalize_image_model_id(model)

    request = ImageRequest(
        prompt=prompt,
        quality=_optional_text_field(body, "quality", DEFAULT_IMAGE_QUALITY),
        size=_optional_text_field(body, "size", DEFAULT_IMAGE_SIZE),
        background=_parse_background(body),
    )
    if not edits:
        if "images" in body:
            raise validation_error(
                "images_not_allowed",
                "Imagens de referência só são aceitas em POST /v1/images/edits.",
            )
        return request
    request.images = _parse_reference_images(body)
    return request


def build_image_payload(request: ImageRequest) -> dict[str, Any]:
    """Corpo enviado ao backend Codex, com ``model`` sempre ``gpt-image-2``."""
    payload: dict[str, Any] = {
        "prompt": request.prompt,
        "model": IMAGE_MODEL_ID,
        "quality": request.quality,
        "size": request.size,
        "background": request.background,
    }
    if request.images:
        payload["images"] = [{"image_url": image_url} for image_url in request.images]
    return payload


def _error_details(body: bytes) -> tuple[str, str]:
    text = body[:IMAGE_ERROR_BODY_BYTES].decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get("error")
        error = error if isinstance(error, dict) else {}
        for source in (error, payload):
            for key in ("message", "detail"):
                message = source.get(key)
                if isinstance(message, str) and message:
                    code = source.get("code")
                    return message, code if isinstance(code, str) else ""
    return text[:IMAGE_ERROR_PREVIEW_CHARS] or "o backend não informou detalhes", ""


def _error_from_response(
    status_code: int, headers: httpx.Headers, body: bytes, credentials: Credentials
) -> GatewayError:
    message, code = _error_details(body)
    message = redact_credential_secrets(message, credentials)
    status = status_code
    error_type = "upstream_error"

    if status_code == 401:
        error_type, code = "authentication_error", "provider_reauth_required"
    elif 300 <= status_code < 400:
        status, code = 502, "upstream_redirect_not_supported"
        message = "o backend de imagens retornou um redirect não suportado"
    elif status_code == 403:
        error_type, code = "permission_error", code or "image_generation_not_allowed"
    elif status_code == 429:
        error_type, code = "rate_limit_error", code or "rate_limit_exceeded"
    elif 400 <= status_code < 500:
        error_type, code = "invalid_request_error", code or "image_request_rejected"
    else:
        status, code = 502, code or "image_generation_failed"

    response_headers = {}
    if retry_after := headers.get("Retry-After"):
        response_headers["Retry-After"] = retry_after
    return GatewayError(
        status,
        f"O backend de imagens do ChatGPT recusou a requisição ({status_code}): {message}",
        error_type,
        code,
        response_headers,
    )


def _timeout_error(message: str) -> GatewayError:
    return GatewayError(504, message, "upstream_error", "image_generation_timeout")


def _invalid_response_error(message: str, code: str = "invalid_image_response") -> GatewayError:
    return GatewayError(502, message, "upstream_error", code)


async def _read_capped(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """Lê até ``limit`` bytes; o booleano indica que o corpo excedeu o limite."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > limit:
            return b"".join(chunks), True
        chunks.append(chunk)
    return b"".join(chunks), False


def _looks_like_image(data: bytes) -> bool:
    """Decodifica a imagem com Pillow para validar integridade completa.

    O backend de imagens do Codex retorna PNG; qualquer outro formato é
    rejeitado. ``verify()`` valida a estrutura do container e ``load()``
    decodifica os pixels, cobrindo arquivos truncados nos dados da imagem.
    """
    from io import BytesIO

    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG":
                return False
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        SyntaxError,
    ):
        return False
    return True


def _has_image(body: bytes) -> bool:
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    data = payload.get("data") if isinstance(payload, dict) else None
    first = data[0] if isinstance(data, list) and data else None
    image = first.get("b64_json") if isinstance(first, dict) else None
    if not isinstance(image, str) or not image.strip():
        return False
    try:
        decoded = base64.b64decode(image, validate=True)
    except (binascii.Error, ValueError):
        return False
    return _looks_like_image(decoded)


async def generate_image(
    base_url: str,
    credentials: Credentials | None,
    request: ImageRequest,
    client: httpx.AsyncClient | None = None,
) -> bytes:
    """Chama o endpoint de geração (ou edição) do Codex e devolve o JSON cru do upstream."""
    credentials = require_usable_credentials(credentials)
    operation = "images/edits" if request.images else "images/generations"
    url = f"{base_url.rstrip('/')}/{operation}"
    headers = {
        "Authorization": f"Bearer {credentials.access_token}",
        "ChatGPT-Account-Id": credentials.account_id,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Originator": "opencode",
        "User-Agent": "opencode/1.0 (darwin; arm64)",
    }
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=IMAGE_GENERATION_TIMEOUT, follow_redirects=False)
    try:
        async with asyncio.timeout(IMAGE_GENERATION_TIMEOUT):
            async with client.stream(
                "POST", url, headers=headers, json=build_image_payload(request)
            ) as response:
                if not 200 <= response.status_code < 300:
                    body, _ = await _read_capped(response, IMAGE_ERROR_BODY_BYTES)
                    raise _error_from_response(
                        response.status_code, response.headers, body, credentials
                    )
                body, size_exceeded = await _read_capped(response, MAX_IMAGE_RESPONSE_BYTES)
    except (TimeoutError, httpx.TimeoutException) as error:
        raise _timeout_error(
            "Tempo esgotado aguardando a geração de imagens do ChatGPT."
        ) from error
    except httpx.HTTPError as error:
        message = redact_credential_secrets(str(error), credentials)
        raise GatewayError(
            502,
            f"Falha ao chamar o backend de imagens do ChatGPT: {message}",
            "upstream_error",
            "image_generation_unreachable",
        ) from error
    finally:
        if owns_client:
            await client.aclose()

    if size_exceeded:
        raise _invalid_response_error(
            "Resposta do backend de imagens do ChatGPT excede o limite permitido.",
            "image_response_too_large",
        )
    if not _has_image(body):
        raise _invalid_response_error(
            "Resposta do backend de imagens do ChatGPT não contém imagem válida."
        )
    return body
