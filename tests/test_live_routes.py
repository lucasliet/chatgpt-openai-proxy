"""Testes das rotas /v1/realtime/* (criação mockada com respx, sideband em servidor WS local)."""

import asyncio
import json
import threading
from http import HTTPStatus

import pytest
import respx
from conftest import create_api_key, create_user_with_credentials
from httpx import ConnectError, Response
from starlette.testclient import WebSocketDenialResponse
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from app import live_sideband

CALLS_URL = "https://chatgpt.com/backend-api/codex/realtime/calls"
SDP_OFFER = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=-\r\n"
SDP_ANSWER = (
    "v=0\r\n"
    "o=- 1 1 IN IP4 0.0.0.0\r\n"
    "s=answer\r\n"
    "t=0 0\r\n"
    "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\n"
    "c=IN IP4 0.0.0.0\r\n"
    "a=rtpmap:111 opus/48000/2\r\n"
)
CALL_ID = "rtc_call_1"


class FakeSideband:
    """Servidor WebSocket local que faz o papel de ``wss://api.openai.com/v1/live/{id}``."""

    def __init__(self):
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.messages: list[str | bytes] = []
        self.closes: list[tuple[int | None, str | None]] = []
        self.reject_statuses: list[int] = []
        self.greeting: str | None = None
        self._loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self.port = 0

    def _process_request(self, connection, request):
        self.requests.append((request.path, {k.lower(): v for k, v in request.headers.items()}))
        if self.reject_statuses:
            status = self.reject_statuses.pop(0)
            return connection.respond(HTTPStatus(status), json.dumps({"error": {"code": "nope"}}))
        return None

    async def _handler(self, connection):
        if self.greeting:
            await connection.send(self.greeting)
        try:
            async for message in connection:
                self.messages.append(message)
                if message == "close-me":
                    await connection.close(1000, "bye")
                    break
                if message == "big-me":
                    await connection.send("x" * 200)
                    continue
                if message == "drop-me":
                    connection.transport.abort()
                    break
                await connection.send(message if isinstance(message, bytes) else f"echo:{message}")
        except ConnectionClosed:
            pass
        await connection.wait_closed()
        self.closes.append((connection.close_code, connection.close_reason))

    async def _run(self):
        async with serve(
            self._handler, "127.0.0.1", 0, process_request=self._process_request
        ) as server:
            self.port = server.sockets[0].getsockname()[1]
            self._ready.set()
            await server.serve_forever()

    def start(self):
        def target():
            asyncio.set_event_loop(self._loop)
            try:
                self._loop.run_until_complete(self._run())
            except asyncio.CancelledError:
                pass

        self._thread = threading.Thread(target=target, daemon=True)
        self._thread.start()
        assert self._ready.wait(5)

    def stop(self):
        for task in asyncio.all_tasks(self._loop):
            self._loop.call_soon_threadsafe(task.cancel)
        self._thread.join(5)


@pytest.fixture()
def sideband(monkeypatch):
    fake = FakeSideband()
    fake.start()
    monkeypatch.setenv("LIVE_SIDEBAND_BASE_URL", f"ws://127.0.0.1:{fake.port}/v1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setattr(live_sideband, "SIDEBAND_RETRY_BACKOFF_S", (0.0, 0.0, 0.0))
    yield fake
    fake.stop()


def upstream_call_response(call_id: str = CALL_ID) -> Response:
    return Response(
        201,
        text=SDP_ANSWER,
        headers={
            "Location": f"https://chatgpt.com/backend-api/codex/realtime/calls/{call_id}",
            "Content-Type": "application/sdp",
        },
    )


def create_call(client, headers, body=None, extra_headers=None):
    payload = {"sdp": SDP_OFFER, "session": {"model": "gpt-live", "voice": "marin"}}
    return client.post(
        "/v1/realtime/calls",
        headers={**headers, **(extra_headers or {})},
        json=payload if body is None else body,
    )


class TestCreateCall:
    @respx.mock
    def test_cria_chamada_com_contrato_nativo(self, client, auth_headers):
        # Given
        route = respx.post(CALLS_URL).mock(return_value=upstream_call_response())

        # When
        response = create_call(
            client,
            auth_headers,
            extra_headers={"Voice-Session-ID": "voice-1", "X-Oai-Attestation": "att-1"},
        )

        # Then
        assert response.status_code == 201
        assert response.headers["content-type"] == "application/sdp"
        assert response.text == SDP_ANSWER
        assert response.headers["x-realtime-call-id"] == CALL_ID
        assert response.headers["location"] == f"/v1/realtime/calls/{CALL_ID}"
        assert response.headers["x-sideband-path"] == f"/v1/realtime/sideband/{CALL_ID}"
        assert response.headers["session-id"] == response.headers["thread-id"]
        assert response.headers["voice-session-id"] == "voice-1"
        assert response.headers["cache-control"] == "no-store"
        sent = route.calls.last.request
        assert dict(sent.url.params) == {"intent": "quicksilver", "architecture": "avas"}
        assert sent.headers["Authorization"] == "Bearer at-acc-alice"
        assert sent.headers["ChatGPT-Account-Id"] == "acc-alice"
        assert sent.headers["OpenAI-Alpha"] == "quicksilver=v2"
        assert (
            sent.headers["X-Session-ID"] == sent.headers["Session-ID"] == sent.headers["Thread-ID"]
        )
        assert sent.headers["X-Session-ID"] == response.headers["x-session-id"]
        assert sent.headers["Voice-Session-ID"] == "voice-1"
        assert sent.headers["X-Oai-Attestation"] == "att-1"
        assert json.loads(sent.content) == {
            "sdp": SDP_OFFER,
            "session": {
                "model": "gpt-live-1.1-codex",
                "delegation": {"type": "client"},
                "audio": {"output": {"voice": "marin"}},
            },
        }

    @respx.mock
    def test_exige_api_key(self, client):
        # Given
        route = respx.post(CALLS_URL)

        # When
        response = client.post("/v1/realtime/calls", json={"sdp": SDP_OFFER})

        # Then
        assert response.status_code == 401
        assert route.call_count == 0

    @respx.mock
    def test_usuario_sem_credencial_chatgpt(self, client, admin_headers):
        # Given
        user = client.post("/admin/users", json={"name": "bob"}, headers=admin_headers).json()
        key = create_api_key(client, user["id"])

        # When
        response = create_call(client, {"Authorization": f"Bearer {key}"})

        # Then
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "no_credentials"

    @respx.mock
    @pytest.mark.parametrize(
        "body, code",
        [
            ({}, "invalid_sdp"),
            ({"sdp": "nao-e-sdp"}, "invalid_sdp"),
            ({"sdp": SDP_OFFER, "session": "x"}, "invalid_session"),
            ({"sdp": SDP_OFFER, "session": {"model": "gpt-5"}}, "unsupported_live_model"),
            ({"sdp": SDP_OFFER, "session": {"type": "realtime"}}, "unsupported_live_session"),
            (
                {"sdp": SDP_OFFER, "session": {"delegation": {"type": "responses"}}},
                "unsupported_live_delegation",
            ),
        ],
    )
    def test_corpo_invalido_nao_chama_o_upstream(self, client, auth_headers, body, code):
        # Given
        route = respx.post(CALLS_URL)

        # When
        response = create_call(client, auth_headers, body)

        # Then
        assert response.status_code == 400
        assert response.json()["error"]["code"] == code
        assert route.call_count == 0

    @respx.mock
    def test_json_malformado_e_corpo_grande(self, client, auth_headers, monkeypatch):
        # Given
        monkeypatch.setattr("app.routers.realtime.MAX_LIVE_CALL_BODY_BYTES", 128)
        headers = {**auth_headers, "Content-Type": "application/json"}

        # When
        malformed = client.post("/v1/realtime/calls", headers=headers, content=b"{x")
        large = client.post("/v1/realtime/calls", headers=headers, json={"sdp": "v=0" + "x" * 300})

        # Then
        assert malformed.json()["error"]["code"] == "invalid_json"
        assert large.status_code == 413

    @respx.mock
    @pytest.mark.parametrize(
        "raw",
        [
            b'{"sdp": "v=0", "session": {"instructions": NaN}}',
            b'{"sdp": "v=0", "session": {"temperature": Infinity}}',
            b'{"sdp": "v=0", "session": {"temperature": -Infinity}}',
            b'{"sdp": "v=0", "session": {"temperature": 1e999}}',
        ],
        ids=["nan", "infinity", "menos-infinity", "overflow"],
    )
    def test_json_nao_padrao_nao_chega_ao_upstream(self, client, auth_headers, raw):
        # Given
        route = respx.post(CALLS_URL)

        # When
        response = client.post(
            "/v1/realtime/calls",
            headers={**auth_headers, "Content-Type": "application/json"},
            content=raw,
        )

        # Then
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_json"
        assert route.call_count == 0

    @respx.mock
    def test_voice_session_id_e_atestado_invalidos(self, client, auth_headers):
        # Given
        route = respx.post(CALLS_URL)

        # When
        voice = create_call(client, auth_headers, extra_headers={"Voice-Session-ID": "a b/c"})
        attestation = create_call(
            client, auth_headers, extra_headers={"X-Oai-Attestation": "a" * 5000}
        )

        # Then
        assert voice.json()["error"]["code"] == "invalid_voice_session_id"
        assert attestation.json()["error"]["code"] == "invalid_attestation"
        assert route.call_count == 0

    @respx.mock
    @pytest.mark.parametrize(
        "upstream_status, error_type, code",
        [
            (401, "authentication_error", "provider_reauth_required"),
            (403, "permission_error", "live_not_allowed"),
            (429, "rate_limit_error", "rate_limit_exceeded"),
            (500, "upstream_error", "live_call_failed"),
        ],
    )
    def test_propaga_erros_do_upstream(
        self, client, auth_headers, upstream_status, error_type, code
    ):
        # Given
        respx.post(CALLS_URL).mock(
            return_value=Response(upstream_status, headers={"Retry-After": "7"}, text="boom")
        )

        # When
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == upstream_status
        assert response.headers["retry-after"] == "7"
        error = response.json()["error"]
        assert (error["type"], error["code"]) == (error_type, code)

    @respx.mock
    def test_redige_segredos_e_usa_codigo_do_upstream(self, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(
            return_value=Response(
                403,
                json={"error": {"message": "token at-acc-alice de acc-alice", "code": "plan"}},
            )
        )

        # When
        response = create_call(client, auth_headers)

        # Then
        error = response.json()["error"]
        assert error["code"] == "plan"
        assert "at-acc-alice" not in error["message"]
        assert "acc-alice" not in error["message"]

    @respx.mock
    def test_upstream_inacessivel_e_sem_call_id(self, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(side_effect=ConnectError("at-acc-alice recusado"))

        # When
        unreachable = create_call(client, auth_headers)
        respx.post(CALLS_URL).mock(return_value=Response(201, text=SDP_ANSWER))
        missing = create_call(client, auth_headers)

        # Then
        assert unreachable.status_code == 502
        assert unreachable.json()["error"]["code"] == "live_call_unreachable"
        assert "at-acc-alice" not in unreachable.json()["error"]["message"]
        assert missing.json()["error"]["code"] == "missing_call_id"

    @respx.mock
    def test_limite_de_chamadas_ativas_por_conta(self, client, auth_headers):
        # Given
        counter = iter(range(100))
        respx.post(CALLS_URL).mock(
            side_effect=lambda request: upstream_call_response(f"rtc_{next(counter)}")
        )
        for _ in range(8):
            assert create_call(client, auth_headers).status_code == 201

        # When
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "live_call_limit_reached"

    @respx.mock
    def test_falha_na_criacao_libera_o_slot(self, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=Response(500, text="boom"))
        for _ in range(10):
            assert create_call(client, auth_headers).status_code == 500

        # When
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == 201


class TestSideband:
    @respx.mock
    def test_relay_bidirecional_texto_e_binario(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers, extra_headers={"X-Oai-Attestation": "att-1"})
        sideband.greeting = "hello"

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            greeting = websocket.receive_text()
            websocket.send_text('{"type":"session.context.append"}')
            text = websocket.receive_text()
            websocket.send_bytes(b"\x00\x01")
            binary = websocket.receive_bytes()

        # Then
        assert (greeting, text, binary) == (
            "hello",
            'echo:{"type":"session.context.append"}',
            b"\x00\x01",
        )
        path, headers = sideband.requests[0]
        assert path == f"/v1/live/{CALL_ID}"
        assert headers["authorization"] == "Bearer at-acc-alice"
        assert headers["chatgpt-account-id"] == "acc-alice"
        assert headers["openai-alpha"] == "quicksilver=v2"
        assert headers["x-oai-attestation"] == "att-1"
        assert headers["session-id"] == headers["thread-id"]

    @respx.mock
    def test_close_normal_do_cliente_chega_ao_upstream(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("ping")
            websocket.receive_text()
            websocket.close(code=1000, reason="fim")

        # Then
        for _ in range(100):
            if sideband.closes:
                break
            threading.Event().wait(0.05)
        assert sideband.closes[0] == (1000, "fim")

    @respx.mock
    def test_close_normal_do_upstream_chega_ao_cliente(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("close-me")
            closed = websocket.receive()

        # Then
        assert closed["type"] == "websocket.close"
        assert (closed["code"], closed["reason"]) == (1000, "bye")

    @respx.mock
    def test_queda_do_upstream_sem_close_frame_nao_vira_close_normal(
        self, sideband, client, auth_headers
    ):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("drop-me")
            closed = websocket.receive()

        # Then
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1011

    @respx.mock
    def test_mensagem_do_upstream_acima_do_limite_vira_close_1009(
        self, sideband, client, auth_headers, monkeypatch
    ):
        # Given
        monkeypatch.setattr("app.live_sideband.MAX_SIDEBAND_MESSAGE_BYTES", 100)
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("big-me")
            closed = websocket.receive()

        # Then
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1009

    @respx.mock
    def test_mensagem_multibyte_acima_do_limite_em_bytes_e_recusada(
        self, sideband, client, auth_headers, monkeypatch
    ):
        # Given
        monkeypatch.setattr("app.live_sideband.MAX_SIDEBAND_MESSAGE_BYTES", 100)
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("ç" * 60)
            closed = websocket.receive()

        # Then
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1009
        assert sideband.messages == []

    @respx.mock
    def test_falha_do_banco_na_checagem_da_key_nao_derruba_o_relay(
        self, sideband, client, auth_headers, monkeypatch
    ):
        # Given
        from sqlalchemy.exc import OperationalError

        monkeypatch.setattr("app.routers.realtime.KEY_REVOCATION_CHECK_INTERVAL_S", 0.02)
        calls = []

        def flaky(api_key_id):
            calls.append(api_key_id)
            if len(calls) < 3:
                raise OperationalError("select", {}, Exception("db fora"))
            return True

        monkeypatch.setattr("app.routers.realtime._is_key_active", flaky)
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            for _ in range(100):
                if len(calls) >= 4:
                    break
                threading.Event().wait(0.02)
            websocket.send_text("oi")
            reply = websocket.receive_text()

        # Then
        assert len(calls) >= 4
        assert reply == "echo:oi"

    @respx.mock
    def test_fim_do_relay_remove_o_estado_da_chamada(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("close-me")
            websocket.receive()

        # When
        for _ in range(100):
            if client.app.state.live_calls.get(CALL_ID) is None:
                break
            threading.Event().wait(0.05)

        # Then
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(
                f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
            ):
                pass
        assert denied.value.status_code == 404

    @respx.mock
    def test_outra_key_nao_acessa_a_chamada(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)
        other_user = create_user_with_credentials(client, "bob", account_id="acc-bob")
        other_headers = {"Authorization": f"Bearer {create_api_key(client, other_user)}"}
        same_user_key = {"Authorization": f"Bearer {create_api_key(client, 1, 'segunda')}"}

        # When
        responses = []
        for headers in (other_headers, same_user_key):
            with pytest.raises(WebSocketDenialResponse) as denied:
                with client.websocket_connect(
                    f"/v1/realtime/sideband/{CALL_ID}", headers=dict(headers)
                ):
                    pass
            responses.append(denied.value)

        # Then
        assert [item.status_code for item in responses] == [404, 404]
        assert responses[0].json()["error"]["code"] == "live_call_not_found"
        assert sideband.requests == []

    @respx.mock
    @pytest.mark.parametrize(
        "path, headers, status, code",
        [
            ("/v1/realtime/sideband/desconhecida", True, 404, "live_call_not_found"),
            ("/v1/realtime/sideband/a..b%20c", True, 404, "live_call_not_found"),
            (f"/v1/realtime/sideband/{CALL_ID}", False, 401, "missing_api_key"),
        ],
    )
    def test_recusa_handshake(self, sideband, client, auth_headers, path, headers, status, code):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(path, headers=dict(auth_headers) if headers else {}):
                pass

        # Then
        assert denied.value.status_code == status
        assert denied.value.json()["error"]["code"] == code

    @respx.mock
    def test_apenas_um_sideband_por_chamada(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as first:
            first.send_text("a")
            first.receive_text()
            with pytest.raises(WebSocketDenialResponse) as denied:
                with client.websocket_connect(
                    f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
                ):
                    pass

        # Then
        assert denied.value.status_code == 409
        assert denied.value.json()["error"]["code"] == "live_sideband_already_connected"

    @respx.mock
    def test_repete_a_conexao_enquanto_o_upstream_responde_404(
        self, sideband, client, auth_headers
    ):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)
        sideband.reject_statuses = [404, 404]

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("oi")
            reply = websocket.receive_text()

        # Then
        assert reply == "echo:oi"
        assert len(sideband.requests) == 3

    @respx.mock
    def test_erro_do_upstream_vira_resposta_http_e_permite_nova_tentativa(
        self, sideband, client, auth_headers
    ):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)
        sideband.reject_statuses = [403]

        # When
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(
                f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
            ):
                pass
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("oi")
            reply = websocket.receive_text()

        # Then
        assert denied.value.status_code == 403
        assert denied.value.json()["error"]["code"] == "nope"
        assert reply == "echo:oi"

    @respx.mock
    def test_upstream_inacessivel(self, sideband, client, auth_headers, monkeypatch):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)
        monkeypatch.setenv("LIVE_SIDEBAND_BASE_URL", "ws://127.0.0.1:1/v1")
        from app.config import get_settings

        get_settings.cache_clear()

        # When
        with pytest.raises(WebSocketDenialResponse) as denied:
            with client.websocket_connect(
                f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
            ):
                pass

        # Then
        assert denied.value.status_code == 502
        assert denied.value.json()["error"]["code"] == "sideband_unreachable"

    @respx.mock
    def test_exclusao_da_conta_encerra_o_relay_ativo(self, sideband, client, auth_headers):
        # Given
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("a")
            websocket.receive_text()
            deleted = client.post("/logout", headers=auth_headers)
            closed = websocket.receive()

        # Then
        assert deleted.status_code == 200
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1001
        assert client.app.state.live_calls.get(CALL_ID) is None

    @respx.mock
    def test_revogar_a_key_encerra_o_relay_ativo(
        self, sideband, client, auth_headers, admin_headers, monkeypatch
    ):
        # Given
        monkeypatch.setattr("app.routers.realtime.KEY_REVOCATION_CHECK_INTERVAL_S", 0.05)
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        create_call(client, auth_headers)
        keys = client.get("/admin/users/1/keys", headers=admin_headers).json()
        key_id = keys["keys"][0]["id"]

        # When
        with client.websocket_connect(
            f"/v1/realtime/sideband/{CALL_ID}", headers=dict(auth_headers)
        ) as websocket:
            websocket.send_text("a")
            websocket.receive_text()
            revoked = client.post(f"/admin/keys/{key_id}/revoke", headers=admin_headers)
            closed = websocket.receive()

        # Then
        assert revoked.status_code == 200
        assert closed["type"] == "websocket.close"
        assert closed["code"] == 1001


class TestCreateCallResponseContract:
    @respx.mock
    def test_timeout_total_mesmo_com_progresso_lento(self, client, auth_headers, monkeypatch):
        # Given
        import app.live as live_module

        monkeypatch.setattr(live_module, "LIVE_CALL_CREATE_TIMEOUT", 0.1)
        route = respx.post(CALLS_URL).mock(return_value=Response(201, text=SDP_ANSWER))

        original_stream = live_module.httpx.AsyncClient.stream

        def slow_stream(self, *args, **kwargs):
            manager = original_stream(self, *args, **kwargs)

            class SlowResponse:
                def __init__(self, manager):
                    self._manager = manager
                    self._response = None
                    self.status_code = None
                    self.headers = None

                async def __aenter__(self):
                    self._response = await self._manager.__aenter__()
                    self.status_code = self._response.status_code
                    self.headers = self._response.headers
                    return self

                async def __aexit__(self, *exc):
                    if self._response is not None:
                        await self._response.aclose()
                    return False

                async def aiter_bytes(self):
                    import asyncio

                    for chunk in [b"v=0", b"\r\nmore"]:
                        await asyncio.sleep(0.07)
                        yield chunk

            return SlowResponse(manager)

        monkeypatch.setattr(live_module.httpx.AsyncClient, "stream", slow_stream)

        # When
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == 504
        assert response.json()["error"]["code"] == "live_call_timeout"
        assert route.call_count == 1
        monkeypatch.setattr(live_module, "LIVE_CALL_CREATE_TIMEOUT", 20.0)
        monkeypatch.setattr(live_module.httpx.AsyncClient, "stream", original_stream)
        respx.post(CALLS_URL).mock(return_value=upstream_call_response())
        recovered = create_call(client, auth_headers)
        assert recovered.status_code == 201

    @respx.mock
    @pytest.mark.parametrize(
        "content",
        [b"not an sdp", b"\xff\xfe\x00", b""],
        ids=["texto", "utf8-invalido", "vazio"],
    )
    def test_corpo_nao_sdp_e_recusado_com_502(self, client, auth_headers, content):
        # Given
        respx.post(CALLS_URL).mock(
            return_value=Response(
                201,
                content=content,
                headers={
                    "Location": f"https://chatgpt.com/backend-api/codex/realtime/calls/{CALL_ID}"
                },
            )
        )

        # When
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_sdp_response"
        assert client.app.state.live_calls.get(CALL_ID) is None


class TestSdpStructureValidation:
    @respx.mock
    @pytest.mark.parametrize(
        "content",
        [
            b"v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=answer\r\n",
            b"v=0\r\ns=x\r\nt=0 0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            b"v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=x\r\nt=0 0\r\n",
        ],
        ids=["sem-midias", "sem-origin", "sem-midias-nem-time"],
    )
    def test_sdp_truncado_sem_estrutura_completa_retorna_502(self, client, auth_headers, content):
        # Given
        respx.post(CALLS_URL).mock(
            return_value=Response(
                201,
                content=content,
                headers={
                    "Location": f"https://chatgpt.com/backend-api/codex/realtime/calls/{CALL_ID}"
                },
            )
        )

        # When
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_sdp_response"
        assert client.app.state.live_calls.get(CALL_ID) is None


class TestSdpVersionAndFieldValidation:
    @respx.mock
    @pytest.mark.parametrize(
        "content",
        [
            b"v=1\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=x\r\nt=0 0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            b"v=0\r\no=\r\ns=\r\nt=\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            b"v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=x\r\nt=0 0\r\n",
            b"v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=x\r\nt=0 0\r\nm=audio\r\n",
        ],
        ids=["versao-errada", "campos-vazios", "m-antes-da-sessao", "m-incompleta"],
    )
    def test_sdp_com_versao_campos_ou_ordem_invalidos_retorna_502(
        self, client, auth_headers, content
    ):
        # Given
        respx.post(CALLS_URL).mock(
            return_value=Response(
                201,
                content=content,
                headers={
                    "Location": f"https://chatgpt.com/backend-api/codex/realtime/calls/{CALL_ID}"
                },
            )
        )

        # When
        response = create_call(client, auth_headers)

        # Then
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "invalid_sdp_response"
