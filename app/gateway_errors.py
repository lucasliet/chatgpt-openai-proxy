"""Erros e helpers comuns dos gateways nativos (GPT-Live e imagens)."""

from fastapi.responses import JSONResponse

from .oauth import Credentials


class GatewayError(Exception):
    """Falha já mapeada para a resposta HTTP do proxy no formato de erro OpenAI."""

    def __init__(
        self,
        status: int,
        message: str,
        error_type: str,
        code: str,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.message = message
        self.error_type = error_type
        self.code = code
        self.headers = headers or {}


def validation_error(code: str, message: str) -> GatewayError:
    """Erro 400 de validação do corpo da requisição."""
    return GatewayError(400, message, "invalid_request_error", code)


def reauth_required_error(code: str, message: str) -> GatewayError:
    """Erro 401 para conta sem credencial ChatGPT utilizável."""
    return GatewayError(401, message, "authentication_error", code)


def redact_credential_secrets(text: str, credentials: Credentials | None) -> str:
    """Remove tokens e account_id de mensagens de erro do upstream."""
    if credentials is None:
        return text
    for secret in (credentials.access_token, credentials.refresh_token, credentials.account_id):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def gateway_error_response(error: GatewayError) -> JSONResponse:
    """Resposta JSON ``{"error": {...}}`` com os headers do erro (ex.: Retry-After)."""
    return JSONResponse(
        status_code=error.status,
        content={
            "error": {
                "message": error.message,
                "type": error.error_type,
                "code": error.code,
            }
        },
        headers=error.headers,
    )


def require_usable_credentials(credentials: Credentials | None) -> Credentials:
    """Garante access token e account_id, exigidos pelos endpoints nativos do Codex."""
    if credentials is None or not credentials.access_token.strip():
        raise reauth_required_error(
            "no_credentials",
            "Sua conta não tem credencial ChatGPT válida. Acesse /login para reconectar.",
        )
    if not credentials.account_id.strip():
        raise reauth_required_error(
            "missing_account_id",
            "A conexão ChatGPT não informa account_id. Acesse /login para reconectar.",
        )
    return credentials
