"""Leitura de corpos JSON com teto de tamanho, para os gateways nativos."""

import json
import math
from typing import Any

from fastapi import Request

from .gateway_errors import GatewayError, validation_error


def _reject_constant(name: str) -> Any:
    raise ValueError(f"constante JSON não padrão: {name}")


def _parse_finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"número fora do intervalo: {text}")
    return value


def _too_large(limit: int) -> GatewayError:
    return GatewayError(
        413,
        f"Corpo da requisição excede o limite de {limit // 1024} KiB.",
        "invalid_request_error",
        "request_too_large",
    )


async def read_json_object(request: Request, limit: int) -> dict[str, Any]:
    """Lê o corpo da requisição sem ultrapassar ``limit`` bytes e exige um objeto JSON."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        raise _too_large(limit)

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise _too_large(limit)
        chunks.append(chunk)

    try:
        body = json.loads(
            b"".join(chunks),
            parse_constant=_reject_constant,
            parse_float=_parse_finite_float,
        )
    except ValueError as error:
        raise validation_error(
            "invalid_json", "Corpo da requisição deve ser um objeto JSON válido."
        ) from error
    if not isinstance(body, dict):
        raise validation_error(
            "invalid_json", "Corpo da requisição deve ser um objeto JSON válido."
        )
    return body
