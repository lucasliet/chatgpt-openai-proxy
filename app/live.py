"""Contrato nativo do GPT-Live (WebRTC) pela assinatura ChatGPT.

Usa exclusivamente a credencial OAuth da conta: não há leitura de
``OPENAI_API_KEY``, provider alternativo ou fallback para a API paga. O áudio
WebRTC flui direto entre o cliente e a OpenAI; o proxy só cria a chamada
(``POST {codex_base_url}/realtime/calls``) e, em ``app/routers/realtime.py``,
faz o relay do canal de controle (sideband).
"""

import asyncio
import copy
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from .codex import CODEX_CLIENT_VERSION
from .gateway_errors import (
    GatewayError,
    redact_credential_secrets,
    require_usable_credentials,
    validation_error,
)
from .oauth import Credentials

LIVE_MODEL_ID = "gpt-live-1.1-codex"
LIVE_CALL_PATH = "realtime/calls"
LIVE_CALL_QUERY = {"intent": "quicksilver", "architecture": "avas"}
LIVE_ALPHA_HEADER = "quicksilver=v2"
LIVE_CALL_CREATE_TIMEOUT = 20.0
MAX_LIVE_SDP_BYTES = 256 * 1024
MAX_LIVE_ERROR_BODY_BYTES = 4 * 1024
MAX_ATTESTATION_BYTES = 4096

_MODEL_ALIASES = {
    "",
    LIVE_MODEL_ID,
    "gpt-live",
    "gpt-live-1",
    "gpt-live-1.1",
    "gpt-live-1-codex",
    "chatgpt/gpt-live",
    "chatgpt/gpt-live-1",
    "chatgpt/gpt-live-1.1",
    f"chatgpt/{LIVE_MODEL_ID}",
}
_CALL_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,200}")


@dataclass(frozen=True)
class LiveCallIds:
    """Identificadores que o Codex espera consistentes entre criação e sideband."""

    session_id: str
    thread_id: str
    voice_session_id: str = ""

    @classmethod
    def generate(cls, voice_session_id: str = "") -> "LiveCallIds":
        session_id = str(uuid.uuid4())
        return cls(session_id, session_id, voice_session_id)


@dataclass(frozen=True)
class LiveCallResult:
    """Chamada criada: resposta SDP do upstream e identificadores da sessão."""

    sdp: str
    call_id: str
    ids: LiveCallIds


def validate_call_id(value: str, code: str = "invalid_live_call_id") -> None:
    """Aceita só IDs seguros para compor URL de sideband."""
    if value in {".", ".."} or not _CALL_ID_PATTERN.fullmatch(value):
        raise validation_error(code, f"id de chamada Live inválido: {value!r}")


def validate_sdp(sdp: Any) -> str:
    """Exige uma oferta WebRTC (``v=0``) de até 256 KiB."""
    if not isinstance(sdp, str) or not sdp.strip():
        raise validation_error("invalid_sdp", "sdp deve ser uma string não vazia")
    if len(sdp.encode("utf-8")) > MAX_LIVE_SDP_BYTES:
        raise validation_error("invalid_sdp", f"sdp excede o limite de {MAX_LIVE_SDP_BYTES} bytes")
    if not sdp.startswith("v=0"):
        raise validation_error("invalid_sdp", "sdp deve começar com uma oferta WebRTC 'v=0'")
    return sdp


def normalize_live_model_id(raw: Any) -> str:
    """Aceita o ID canônico e aliases; qualquer outro modelo é recusado."""
    if isinstance(raw, str) and raw.strip().lower() in _MODEL_ALIASES:
        return LIVE_MODEL_ID
    raise validation_error(
        "unsupported_live_model",
        f"Modelo {raw!r} não é suportado no endpoint GPT-Live. "
        f"Use {LIVE_MODEL_ID!r} ou o alias 'gpt-live'.",
    )


def _normalize_delegation(session: dict[str, Any]) -> None:
    if "delegation" not in session:
        session["delegation"] = {"type": "client"}
        return
    delegation = session["delegation"]
    if not isinstance(delegation, dict):
        raise validation_error("invalid_delegation", "delegation deve ser um objeto JSON.")
    delegation_type = delegation.get("type")
    if delegation_type is None or (
        isinstance(delegation_type, str) and not delegation_type.strip()
    ):
        delegation["type"] = "client"
    elif delegation_type != "client":
        raise validation_error(
            "unsupported_live_delegation",
            "Somente delegation.type='client' é suportado; "
            "a delegação Responses ficará com o cliente pelo sideband.",
        )
    if "ack_filler" in delegation and not isinstance(delegation["ack_filler"], bool):
        raise validation_error(
            "invalid_delegation", "delegation.ack_filler deve ser booleano quando informado."
        )


def _object_field(container: dict[str, Any], key: str, message: str) -> dict[str, Any]:
    value = container.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise validation_error("invalid_audio", message)
    return value


def _normalize_audio(session: dict[str, Any]) -> None:
    voice = ""
    if "voice" in session:
        raw_voice = session.pop("voice")
        if not isinstance(raw_voice, str) or not raw_voice.strip():
            raise validation_error("invalid_voice", "voice deve ser uma string não vazia.")
        voice = raw_voice.strip()

    audio = _object_field(session, "audio", "audio deve ser um objeto JSON.")
    output = _object_field(audio, "output", "audio.output deve ser um objeto JSON.")
    if voice:
        output["voice"] = voice
    elif "voice" in output:
        output_voice = output["voice"]
        if not isinstance(output_voice, str) or not output_voice.strip():
            raise validation_error(
                "invalid_voice", "audio.output.voice deve ser uma string não vazia."
            )
        output["voice"] = output_voice.strip()

    if output:
        audio["output"] = output
    else:
        audio.pop("output", None)
    if audio:
        session["audio"] = audio
    else:
        session.pop("audio", None)


def prepare_live_session(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Normaliza ``session`` para o contrato quicksilver (delegação ``client``).

    Remove IDs enviados pelo cliente, fixa o modelo canônico, recusa sessões
    Realtime padrão e delegações não suportadas. ``voice`` é opcional: sem ela
    vale a preferência da conta ChatGPT.
    """
    session = copy.deepcopy(raw or {})
    for key in ("id", "session_id", "voice_session_id"):
        session.pop(key, None)

    session["model"] = normalize_live_model_id(session.get("model", ""))
    if "type" in session:
        session_type = session.pop("type")
        if not isinstance(session_type, str) or session_type.strip().lower() != "quicksilver":
            raise validation_error(
                "unsupported_live_session",
                "O endpoint aceita somente sessões GPT-Live (delegação client); "
                "sessões Realtime padrão não são suportadas.",
            )
    _normalize_delegation(session)
    _normalize_audio(session)
    return session


def build_live_headers(
    credentials: Credentials | None, ids: LiveCallIds, attestation: str = ""
) -> dict[str, str]:
    """Headers nativos do Codex, com Bearer e Account ID da conexão OAuth."""
    credentials = require_usable_credentials(credentials)
    if len(attestation.encode("utf-8")) > MAX_ATTESTATION_BYTES:
        raise validation_error(
            "invalid_attestation",
            f"X-Oai-Attestation excede o limite de {MAX_ATTESTATION_BYTES} bytes.",
        )
    headers = {
        "Authorization": f"Bearer {credentials.access_token}",
        "ChatGPT-Account-Id": credentials.account_id,
        "OpenAI-Alpha": LIVE_ALPHA_HEADER,
        "X-Session-ID": ids.session_id,
        "Session-ID": ids.session_id,
        "Thread-ID": ids.thread_id,
        "Originator": "opencode",
        "User-Agent": "opencode/1.0 (darwin; arm64)",
        "Version": CODEX_CLIENT_VERSION,
    }
    if ids.voice_session_id:
        headers["Voice-Session-ID"] = ids.voice_session_id
    if attestation:
        headers["X-Oai-Attestation"] = attestation
    return headers


def parse_call_id(location: str, session_header: str) -> str:
    """Extrai o call_id de ``Location`` (``.../calls/{id}``) ou ``OpenAI-Session-ID``."""
    try:
        path = urlsplit(location.strip()).path
    except ValueError:
        path = ""
    segments = [part for part in path.split("/") if part]
    if len(segments) >= 2 and segments[-2] in {"calls", "live"}:
        candidate = segments[-1].strip()
        if _is_valid_call_id(candidate):
            return candidate
    if _is_valid_call_id(session_header):
        return session_header
    raise GatewayError(
        502,
        "Resposta GPT-Live não trouxe um call_id válido.",
        "upstream_error",
        "missing_call_id",
    )


def _is_valid_call_id(value: str) -> bool:
    try:
        validate_call_id(value)
    except GatewayError:
        return False
    return True


def sideband_url(base_url: str, call_id: str) -> str:
    """URL WebSocket do canal de controle da chamada."""
    validate_call_id(call_id)
    return f"{base_url.rstrip('/')}/live/{quote(call_id, safe='')}"


def _error_message_and_code(body: bytes) -> tuple[str, str]:
    text = body[:MAX_LIVE_ERROR_BODY_BYTES].decode("utf-8", "replace").strip()
    try:
        payload = json.loads(text)
    except ValueError:
        return text or "upstream realtime call creation failed", ""
    if isinstance(payload, dict):
        error = payload.get("error")
        for source in (error if isinstance(error, dict) else {}, payload):
            message = source.get("message")
            if isinstance(message, str) and message:
                code = source.get("code")
                return message, code if isinstance(code, str) else ""
    return "upstream realtime call creation failed", ""


def _error_from_response(
    status_code: int, headers: httpx.Headers, body: bytes, credentials: Credentials
) -> GatewayError:
    message, code = _error_message_and_code(body)
    message = redact_credential_secrets(message, credentials)
    error_type = "upstream_error"
    if status_code == 401:
        error_type, code = "authentication_error", code or "provider_reauth_required"
    elif status_code == 403:
        error_type, code = "permission_error", code or "live_not_allowed"
    elif status_code == 429:
        error_type, code = "rate_limit_error", code or "rate_limit_exceeded"
    else:
        code = code or "live_call_failed"
    response_headers = {}
    if retry_after := headers.get("Retry-After"):
        response_headers["Retry-After"] = retry_after
    status = status_code if 400 <= status_code < 600 else 502
    return GatewayError(
        status,
        f"GPT-Live recusou a chamada ({status_code}): {message}",
        error_type,
        code,
        response_headers,
    )


def _is_valid_sdp_answer(sdp: str) -> bool:
    """Valida versão, campos obrigatórios e sintaxe mínima de um SDP answer (RFC 4566).

    Exige ``v=0`` na primeira linha, campos ``o=``/``s=``/``t=`` não-vazios na
    seção de sessão e ao menos uma linha ``m=`` com mídia, porta, protocolo e
    formato — a estrutura mínima para o cliente WebRTC negociar áudio.
    """
    lines = sdp.lstrip("\ufeff").replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "v=0":
        return False

    session_fields: dict[str, str] = {}
    has_media = False
    seen_media = False
    for line in lines[1:]:
        line = line.strip()
        if "=" not in line:
            continue
        field, _, value = line.partition("=")
        if field == "m":
            seen_media = True
            parts = value.split()
            if len(parts) >= 4 and parts[0] and parts[1] and parts[2] and parts[3]:
                has_media = True
        elif field in {"o", "s", "t"}:
            if seen_media:
                return False
            session_fields[field] = value.strip()

    return all(session_fields.get(f) for f in ("o", "s", "t")) and has_media


async def create_live_call(
    base_url: str,
    credentials: Credentials | None,
    offer: Any,
    raw_session: dict[str, Any] | None,
    ids: LiveCallIds,
    attestation: str = "",
    client: httpx.AsyncClient | None = None,
) -> LiveCallResult:
    """Cria a chamada no Codex e devolve a resposta SDP com o call_id."""
    sdp = validate_sdp(offer)
    if ids.voice_session_id:
        validate_call_id(ids.voice_session_id, "invalid_voice_session_id")
    session = prepare_live_session(raw_session)
    headers = build_live_headers(credentials, ids, attestation)
    credentials = require_usable_credentials(credentials)

    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=LIVE_CALL_CREATE_TIMEOUT, follow_redirects=False)
    try:
        async with asyncio.timeout(LIVE_CALL_CREATE_TIMEOUT):
            async with client.stream(
                "POST",
                f"{base_url.rstrip('/')}/{LIVE_CALL_PATH}",
                params=LIVE_CALL_QUERY,
                headers={**headers, "Content-Type": "application/json", "Accept": "*/*"},
                json={"sdp": sdp, "session": session},
            ) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_LIVE_SDP_BYTES:
                        break
                status_code, response_headers = response.status_code, response.headers
    except (TimeoutError, httpx.TimeoutException) as error:
        raise GatewayError(
            504,
            "Tempo esgotado ao criar a chamada GPT-Live.",
            "upstream_error",
            "live_call_timeout",
        ) from error
    except httpx.HTTPError as error:
        message = redact_credential_secrets(str(error), credentials)
        raise GatewayError(
            502,
            f"Falha ao criar chamada GPT-Live: {message}",
            "upstream_error",
            "live_call_unreachable",
        ) from error
    finally:
        if owns_client:
            await client.aclose()

    if not 200 <= status_code < 300:
        raise _error_from_response(status_code, response_headers, bytes(body), credentials)
    if not body or len(body) > MAX_LIVE_SDP_BYTES:
        raise GatewayError(
            502,
            "Resposta SDP do GPT-Live está vazia ou excede o limite permitido.",
            "upstream_error",
            "invalid_sdp_response",
        )
    try:
        sdp_answer = bytes(body).decode("utf-8")
    except UnicodeDecodeError as error:
        raise GatewayError(
            502,
            "Resposta do GPT-Live não é um SDP answer UTF-8 válido.",
            "upstream_error",
            "invalid_sdp_response",
        ) from error
    if not _is_valid_sdp_answer(sdp_answer):
        raise GatewayError(
            502,
            "Resposta do GPT-Live não contém um SDP answer válido.",
            "upstream_error",
            "invalid_sdp_response",
        )
    call_id = parse_call_id(
        response_headers.get("Location", ""), response_headers.get("OpenAI-Session-ID", "")
    )
    return LiveCallResult(sdp=sdp_answer, call_id=call_id, ids=ids)
