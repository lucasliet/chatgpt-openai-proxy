"""Testes das rotas /v1/images/* (backend de imagens do Codex mockado com respx)."""

import base64
import json

import pytest
import respx
from httpx import ConnectError, Response, TimeoutException

from app.images import (
    MAX_IMAGE_REFERENCES,
    is_valid_image_data_url,
    normalize_image_model_id,
    parse_image_request,
)

GENERATIONS_URL = "https://chatgpt.com/backend-api/codex/images/generations"
EDITS_URL = "https://chatgpt.com/backend-api/codex/images/edits"


def _make_image(fmt: str = "PNG") -> bytes:
    """Gera uma imagem 1x1 válida e decodificável no formato pedido."""
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    mode = "RGB" if fmt == "JPEG" else "RGBA"
    Image.new(mode, (1, 1), (255, 0, 0, 255)).save(buf, format=fmt)
    return buf.getvalue()


PNG_BYTES = _make_image("PNG")
PNG_B64 = base64.b64encode(PNG_BYTES).decode()
DATA_URL = f"data:image/png;base64,{PNG_B64}"
UPSTREAM_OK = {"data": [{"b64_json": PNG_B64}]}


class TestDataUrlValidation:
    @pytest.mark.parametrize(
        "url",
        [
            DATA_URL,
            f"DATA:IMAGE/PNG;BASE64,{PNG_B64}",
            f"data:image/svg+xml;base64,{PNG_B64}",
            f"data:image/png;charset=utf-8;base64,{PNG_B64}",
        ],
        ids=["png", "maiusculas", "subtipo-composto", "com-parametro"],
    )
    def test_aceita_data_url_valida(self, url):
        # Given
        # When
        valid = is_valid_image_data_url(url)

        # Then
        assert valid is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://example.com/a.png",
            "data:text/plain;base64,aGk=",
            "data:image/png,aGk=",
            "data:image/png;base64,",
            "data:image/png;base64,aGk",
            "data:image/png;base64,aG k=",
            "data:image/png;base64,aGk=\n",
            "data:image/png;base64,aGl=",
            "data:image/png;;base64,aGk=",
            "data:image/;base64,aGk=",
            f"data:image/{'x' * 300};base64,aGk=",
            "data:image/png;base64,é",
            None,
            42,
        ],
        ids=[
            "remota",
            "nao-imagem",
            "sem-base64",
            "vazio",
            "sem-padding",
            "espaco",
            "quebra-de-linha",
            "bits-finais-nao-canonicos",
            "parametro-vazio",
            "sem-subtipo",
            "cabecalho-grande",
            "nao-ascii",
            "nulo",
            "numero",
        ],
    )
    def test_recusa_data_url_invalida(self, url):
        # Given
        # When
        valid = is_valid_image_data_url(url)

        # Then
        assert valid is False


class TestParseImageRequest:
    def test_aplica_defaults(self):
        # Given
        body = {"prompt": "uma raposa"}

        # When
        request = parse_image_request(body, edits=False)

        # Then
        assert (request.quality, request.size, request.background) == ("auto", "auto", "opaque")
        assert request.images == []

    @pytest.mark.parametrize(
        "body, edits, code",
        [
            ({}, False, "invalid_prompt"),
            ({"prompt": "   "}, False, "invalid_prompt"),
            ({"prompt": "x", "model": "dall-e-3"}, False, "unsupported_image_model"),
            ({"prompt": "x", "model": 3}, False, "invalid_model"),
            ({"prompt": "x", "background": "glass"}, False, "invalid_background"),
            ({"prompt": "x", "background": 1}, False, "invalid_background"),
            ({"prompt": "x", "quality": ""}, False, "invalid_quality"),
            ({"prompt": "x", "size": 5}, False, "invalid_size"),
            ({"prompt": "x", "images": []}, False, "images_not_allowed"),
            ({"prompt": "x"}, True, "missing_reference_images"),
            ({"prompt": "x", "images": []}, True, "missing_reference_images"),
            ({"prompt": "x", "images": ["data"]}, True, "invalid_reference_image"),
            (
                {"prompt": "x", "images": [{"image_url": "https://a/b.png"}]},
                True,
                "invalid_reference_image",
            ),
            (
                {"prompt": "x", "images": [{"image_url": DATA_URL}] * (MAX_IMAGE_REFERENCES + 1)},
                True,
                "too_many_reference_images",
            ),
        ],
        ids=lambda value: value if isinstance(value, str) else "",
    )
    def test_rejeita_corpo_invalido(self, body, edits, code):
        # Given
        from app.gateway_errors import GatewayError

        # When
        with pytest.raises(GatewayError) as raised:
            parse_image_request(body, edits)

        # Then
        assert raised.value.status == 400
        assert raised.value.code == code

    def test_corpo_que_nao_e_objeto(self):
        # Given
        from app.gateway_errors import GatewayError

        # When
        with pytest.raises(GatewayError) as raised:
            parse_image_request(["prompt"], edits=False)

        # Then
        assert raised.value.code == "invalid_json"

    @pytest.mark.parametrize("alias", ["", "gpt-image-2", "GPT-IMAGE", "chatgpt/gpt-image-2"])
    def test_aceita_aliases_do_modelo(self, alias):
        # Given
        # When
        model = normalize_image_model_id(alias)

        # Then
        assert model == "gpt-image-2"


class TestImageGenerations:
    @respx.mock
    def test_gera_imagem_e_repassa_resposta_crua(self, client, auth_headers):
        # Given
        route = respx.post(GENERATIONS_URL).mock(return_value=Response(200, json=UPSTREAM_OK))

        # When
        response = client.post(
            "/v1/images/generations",
            headers=auth_headers,
            json={"prompt": "raposa", "model": "gpt-image", "background": " Transparent "},
        )

        # Then
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/json"
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == UPSTREAM_OK
        sent = route.calls.last.request
        assert sent.headers["Authorization"] == "Bearer at-acc-alice"
        assert sent.headers["ChatGPT-Account-Id"] == "acc-alice"
        assert json.loads(sent.content) == {
            "prompt": "raposa",
            "model": "gpt-image-2",
            "quality": "auto",
            "size": "auto",
            "background": "transparent",
        }

    @respx.mock
    def test_edicao_envia_imagens_de_referencia(self, client, auth_headers):
        # Given
        route = respx.post(EDITS_URL).mock(return_value=Response(200, json=UPSTREAM_OK))

        # When
        response = client.post(
            "/v1/images/edits",
            headers=auth_headers,
            json={"prompt": "combine", "images": [{"image_url": DATA_URL}]},
        )

        # Then
        assert response.status_code == 200
        assert json.loads(route.calls.last.request.content)["images"] == [{"image_url": DATA_URL}]

    @respx.mock
    def test_exige_api_key(self, client):
        # Given
        route = respx.post(GENERATIONS_URL)

        # When
        response = client.post("/v1/images/generations", json={"prompt": "x"})

        # Then
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "missing_api_key"
        assert route.call_count == 0

    @respx.mock
    def test_corpo_invalido_nao_chama_o_upstream(self, client, auth_headers):
        # Given
        route = respx.post(GENERATIONS_URL)

        # When
        response = client.post(
            "/v1/images/generations", headers=auth_headers, json={"prompt": "x", "images": []}
        )

        # Then
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "images_not_allowed"
        assert route.call_count == 0

    @respx.mock
    def test_json_malformado(self, client, auth_headers):
        # Given
        # When
        response = client.post(
            "/v1/images/generations",
            headers={**auth_headers, "Content-Type": "application/json"},
            content=b"{nope",
        )

        # Then
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_json"

    @respx.mock
    def test_corpo_acima_do_limite_e_recusado(self, client, auth_headers, monkeypatch):
        # Given
        monkeypatch.setattr("app.routers.images.MAX_IMAGE_REQUEST_BYTES", 64)
        route = respx.post(GENERATIONS_URL)

        # When
        response = client.post(
            "/v1/images/generations", headers=auth_headers, json={"prompt": "x" * 200}
        )

        # Then
        assert response.status_code == 413
        assert response.json()["error"]["code"] == "request_too_large"
        assert route.call_count == 0

    def test_usuario_sem_credencial_recebe_401(self, client, admin_headers):
        # Given
        from conftest import create_api_key

        user = client.post("/admin/users", json={"name": "bob"}, headers=admin_headers).json()
        key = create_api_key(client, user["id"])

        # When
        response = client.post(
            "/v1/images/generations",
            headers={"Authorization": f"Bearer {key}"},
            json={"prompt": "x"},
        )

        # Then
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "no_credentials"


class TestImageUpstreamErrors:
    @respx.mock
    @pytest.mark.parametrize(
        "upstream_status, status, error_type, code",
        [
            (401, 401, "authentication_error", "provider_reauth_required"),
            (403, 403, "permission_error", "image_generation_not_allowed"),
            (429, 429, "rate_limit_error", "rate_limit_exceeded"),
            (422, 422, "invalid_request_error", "image_request_rejected"),
            (500, 502, "upstream_error", "image_generation_failed"),
            (302, 502, "upstream_error", "upstream_redirect_not_supported"),
        ],
    )
    def test_mapeia_status_do_upstream(
        self, client, auth_headers, upstream_status, status, error_type, code
    ):
        # Given
        respx.post(GENERATIONS_URL).mock(return_value=Response(upstream_status, text="boom"))

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == status
        error = response.json()["error"]
        assert (error["type"], error["code"]) == (error_type, code)

    @respx.mock
    def test_preserva_retry_after_e_usa_codigo_do_upstream(self, client, auth_headers):
        # Given
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(
                429,
                headers={"Retry-After": "12"},
                json={"error": {"message": "slow down", "code": "usage_limit"}},
            )
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 429
        assert response.headers["retry-after"] == "12"
        assert response.json()["error"]["code"] == "usage_limit"
        assert "slow down" in response.json()["error"]["message"]

    @respx.mock
    def test_redige_segredos_na_mensagem_do_upstream(self, client, auth_headers):
        # Given
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(400, text="token at-acc-alice conta acc-alice rt-acc-alice")
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        message = response.json()["error"]["message"]
        assert "at-acc-alice" not in message
        assert "acc-alice" not in message
        assert "[redacted]" in message

    @respx.mock
    @pytest.mark.parametrize(
        "body",
        [b"", b"nao-e-json", b'{"data": []}', b'{"data": [{"b64_json": "  "}]}', b"[1]"],
        ids=["vazio", "texto", "sem-itens", "imagem-vazia", "lista"],
    )
    def test_resposta_sem_imagem_valida(self, client, auth_headers, body):
        # Given
        respx.post(GENERATIONS_URL).mock(return_value=Response(200, content=body))

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"

    @respx.mock
    def test_resposta_acima_do_limite(self, client, auth_headers, monkeypatch):
        # Given
        monkeypatch.setattr("app.images.MAX_IMAGE_RESPONSE_BYTES", 16)
        respx.post(GENERATIONS_URL).mock(return_value=Response(200, json=UPSTREAM_OK))

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "image_response_too_large"

    @respx.mock
    def test_timeout_do_upstream(self, client, auth_headers):
        # Given
        respx.post(GENERATIONS_URL).mock(side_effect=TimeoutException("lento"))

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "image_generation_timeout"

    @respx.mock
    def test_upstream_inacessivel(self, client, auth_headers):
        # Given
        respx.post(GENERATIONS_URL).mock(side_effect=ConnectError("at-acc-alice recusado"))

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        error = response.json()["error"]
        assert error["code"] == "image_generation_unreachable"
        assert "at-acc-alice" not in error["message"]


class TestImagePayloadContract:
    @respx.mock
    @pytest.mark.parametrize(
        "b64_value",
        [
            "not-base64!!!",
            "aGVsbG8gd29ybGQ=",
            "",
            None,
        ],
        ids=["base64-invalido", "nao-e-imagem", "vazio", "nulo"],
    )
    def test_b64_json_invalido_retorna_502(self, client, auth_headers, b64_value):
        # Given
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(200, json={"data": [{"b64_json": b64_value}]})
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"

    @respx.mock
    def test_png_valido_passa(self, client, auth_headers):
        # Given
        respx.post(GENERATIONS_URL).mock(return_value=Response(200, json=UPSTREAM_OK))

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 200
        assert response.json() == UPSTREAM_OK


class TestImageSignatureValidation:
    @respx.mock
    @pytest.mark.parametrize(
        "payload",
        [
            b"RIFF\x00\x00\x00\x00WAVEfmt ",
            b"RIFF\x00\x00\x00\x00AVI LIST",
            b"<?xml version='1.0'?><root><not-svg/></root>",
            b"<html><body>nope</body></html>",
        ],
        ids=["wav", "avi", "xml-nao-svg", "html"],
    )
    def test_arquivo_nao_imagem_e_recusado(self, client, auth_headers, payload):
        # Given
        import base64 as b64

        fake_b64 = b64.b64encode(payload).decode()
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(200, json={"data": [{"b64_json": fake_b64}]})
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"

    @respx.mock
    def test_png_valido_passa(self, client, auth_headers):
        # Given
        import base64 as b64

        good_b64 = b64.b64encode(PNG_BYTES).decode()
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(200, json={"data": [{"b64_json": good_b64}]})
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 200

    @respx.mock
    @pytest.mark.parametrize(
        "payload",
        [
            _make_image("JPEG"),
            _make_image("WEBP"),
            _make_image("GIF"),
        ],
        ids=["jpeg", "webp", "gif"],
    )
    def test_formato_nao_png_e_recusado(self, client, auth_headers, payload):
        # Given
        import base64 as b64

        good_b64 = b64.b64encode(payload).decode()
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(200, json={"data": [{"b64_json": good_b64}]})
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"


class TestImageIntegrityValidation:
    @respx.mock
    def test_png_truncado_com_assinatura_valida_retorna_502(self, client, auth_headers):
        # Given
        import base64 as b64

        truncated = PNG_BYTES[: len(PNG_BYTES) // 2]
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(
                200, json={"data": [{"b64_json": b64.b64encode(truncated).decode()}]}
            )
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"


class TestImageDecompressionBomb:
    @respx.mock
    def test_imagem_com_dimensoes_excessivas_retorna_502(self, client, auth_headers, monkeypatch):
        # Given
        import base64 as b64
        import struct
        import zlib

        # PNG mínimo com IHDR declarando 100000x100000 (acima do limite Pillow)
        ihdr = struct.pack(">IIBBBBB", 100000, 100000, 8, 2, 0, 0, 0)
        ihdr_crc = zlib.crc32(b"IHDR" + ihdr) & 0xFFFFFFFF
        png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", len(ihdr))
            + b"IHDR"
            + ihdr
            + struct.pack(">I", ihdr_crc)
        )
        monkeypatch.setattr("PIL.Image.MAX_IMAGE_PIXELS", 1000)
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(200, json={"data": [{"b64_json": b64.b64encode(png).decode()}]})
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"


class TestImagePixelDecoding:
    @respx.mock
    def test_jpeg_truncado_nos_dados_retorna_502(self, client, auth_headers):
        # Given
        import base64 as b64

        jpeg_bytes = _make_image("JPEG")
        truncated = jpeg_bytes[: len(jpeg_bytes) // 2]
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(
                200, json={"data": [{"b64_json": b64.b64encode(truncated).decode()}]}
            )
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"

    @respx.mock
    def test_png_truncado_nos_pixels_retorna_502(self, client, auth_headers):
        # Given
        import base64 as b64

        truncated = PNG_BYTES[: len(PNG_BYTES) * 3 // 4]
        respx.post(GENERATIONS_URL).mock(
            return_value=Response(
                200, json={"data": [{"b64_json": b64.b64encode(truncated).decode()}]}
            )
        )

        # When
        response = client.post("/v1/images/generations", headers=auth_headers, json={"prompt": "x"})

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_image_response"
