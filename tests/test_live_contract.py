"""Testes unitários do contrato GPT-Live e do registro de chamadas (offline)."""

import asyncio
from datetime import UTC, datetime

import pytest

from app import live_calls
from app.gateway_errors import GatewayError
from app.live import (
    LIVE_MODEL_ID,
    LiveCallIds,
    build_live_headers,
    normalize_live_model_id,
    parse_call_id,
    prepare_live_session,
    sideband_url,
    validate_call_id,
    validate_sdp,
)
from app.live_calls import LiveCall, LiveCallRegistry
from app.live_sideband import clamp_close_reason, sendable_close_frame
from app.oauth import Credentials

CREATED_AT = datetime(2026, 1, 1, tzinfo=UTC)
CREDENTIALS = Credentials("at-secret", "rt-secret", "acc-1", 0)


class TestPrepareLiveSession:
    def test_aplica_defaults_do_contrato_quicksilver(self):
        # Given
        # When
        session = prepare_live_session(None)

        # Then
        assert session == {"model": LIVE_MODEL_ID, "delegation": {"type": "client"}}

    def test_remove_ids_do_cliente_e_normaliza_modelo_e_voz(self):
        # Given
        raw = {
            "id": "x",
            "session_id": "y",
            "voice_session_id": "z",
            "model": "GPT-Live",
            "type": "quicksilver",
            "voice": " marin ",
            "instructions": "Seja breve",
        }

        # When
        session = prepare_live_session(raw)

        # Then
        assert session == {
            "model": LIVE_MODEL_ID,
            "delegation": {"type": "client"},
            "audio": {"output": {"voice": "marin"}},
            "instructions": "Seja breve",
        }
        assert "id" in raw

    def test_sem_voz_vale_a_preferencia_da_conta(self):
        # Given
        # When
        session = prepare_live_session({"audio": {"output": {}}})

        # Then
        assert "audio" not in session

    def test_preserva_voz_em_audio_output(self):
        # Given
        # When
        session = prepare_live_session({"audio": {"output": {"voice": " cedar "}}})

        # Then
        assert session["audio"] == {"output": {"voice": "cedar"}}

    @pytest.mark.parametrize(
        "raw, code",
        [
            ({"model": "gpt-5"}, "unsupported_live_model"),
            ({"model": 3}, "unsupported_live_model"),
            ({"type": "realtime"}, "unsupported_live_session"),
            ({"type": 1}, "unsupported_live_session"),
            ({"delegation": {"type": "responses"}}, "unsupported_live_delegation"),
            ({"delegation": "client"}, "invalid_delegation"),
            ({"delegation": None}, "invalid_delegation"),
            ({"delegation": {"ack_filler": "sim"}}, "invalid_delegation"),
            ({"voice": ""}, "invalid_voice"),
            ({"voice": 3}, "invalid_voice"),
            ({"audio": []}, "invalid_audio"),
            ({"audio": {"output": "x"}}, "invalid_audio"),
            ({"audio": {"output": {"voice": 5}}}, "invalid_voice"),
        ],
    )
    def test_rejeita_sessao_invalida(self, raw, code):
        # Given
        # When
        with pytest.raises(GatewayError) as raised:
            prepare_live_session(raw)

        # Then
        assert raised.value.status == 400
        assert raised.value.code == code

    def test_delegation_client_completa_e_aceita(self):
        # Given
        raw = {"delegation": {"type": "client", "ack_filler": True}}

        # When
        session = prepare_live_session(raw)

        # Then
        assert session["delegation"] == {"type": "client", "ack_filler": True}


class TestLiveIdentifiers:
    @pytest.mark.parametrize(
        "alias", ["", "gpt-live", "GPT-LIVE-1.1", "chatgpt/gpt-live-1.1-codex"]
    )
    def test_aliases_do_modelo(self, alias):
        # Given
        # When
        model = normalize_live_model_id(alias)

        # Then
        assert model == LIVE_MODEL_ID

    @pytest.mark.parametrize("value", ["", ".", "..", "a/b", "a b", "x" * 201, "ç"])
    def test_call_id_invalido(self, value):
        # Given
        # When
        with pytest.raises(GatewayError) as raised:
            validate_call_id(value)

        # Then
        assert raised.value.code == "invalid_live_call_id"

    @pytest.mark.parametrize("sdp", ["", "  ", None, "m=audio", "v=0" + "x" * (256 * 1024)])
    def test_sdp_invalido(self, sdp):
        # Given
        # When
        with pytest.raises(GatewayError) as raised:
            validate_sdp(sdp)

        # Then
        assert raised.value.code == "invalid_sdp"

    @pytest.mark.parametrize(
        "location, header, expected",
        [
            ("https://chatgpt.com/backend-api/codex/realtime/calls/rtc_1", "", "rtc_1"),
            ("/v1/live/call-2?x=1", "", "call-2"),
            ("/unrelated/path", "hdr-3", "hdr-3"),
            ("", "hdr-4", "hdr-4"),
        ],
    )
    def test_parse_call_id(self, location, header, expected):
        # Given
        # When
        call_id = parse_call_id(location, header)

        # Then
        assert call_id == expected

    def test_location_malformado_cai_no_header_alternativo(self):
        # Given
        # When
        call_id = parse_call_id("http://[", "hdr-5")

        # Then
        assert call_id == "hdr-5"

    def test_parse_call_id_sem_id_valido(self):
        # Given
        # When
        with pytest.raises(GatewayError) as raised:
            parse_call_id("/calls/..", "a/b")

        # Then
        assert raised.value.status == 502
        assert raised.value.code == "missing_call_id"

    def test_sideband_url_escapa_o_call_id(self):
        # Given
        # When
        url = sideband_url("wss://api.openai.com/v1/", "rtc:1")

        # Then
        assert url == "wss://api.openai.com/v1/live/rtc%3A1"


class TestLiveHeaders:
    def test_headers_nativos_com_ids_consistentes(self):
        # Given
        ids = LiveCallIds.generate("voice-1")

        # When
        headers = build_live_headers(CREDENTIALS, ids, "att")

        # Then
        assert headers["Authorization"] == "Bearer at-secret"
        assert headers["ChatGPT-Account-Id"] == "acc-1"
        assert headers["OpenAI-Alpha"] == "quicksilver=v2"
        assert headers["X-Session-ID"] == headers["Session-ID"] == headers["Thread-ID"]
        assert headers["Voice-Session-ID"] == "voice-1"
        assert headers["X-Oai-Attestation"] == "att"

    def test_sem_voz_nem_atestado_omite_os_headers(self):
        # Given
        # When
        headers = build_live_headers(CREDENTIALS, LiveCallIds.generate())

        # Then
        assert "Voice-Session-ID" not in headers
        assert "X-Oai-Attestation" not in headers

    @pytest.mark.parametrize(
        "credentials, code",
        [
            (None, "no_credentials"),
            (Credentials("", "", "acc", 0), "no_credentials"),
            (Credentials("at", "", " ", 0), "missing_account_id"),
        ],
    )
    def test_exige_credencial_completa(self, credentials, code):
        # Given
        # When
        with pytest.raises(GatewayError) as raised:
            build_live_headers(credentials, LiveCallIds.generate())

        # Then
        assert raised.value.status == 401
        assert raised.value.code == code

    def test_atestado_grande_demais(self):
        # Given
        # When
        with pytest.raises(GatewayError) as raised:
            build_live_headers(CREDENTIALS, LiveCallIds.generate(), "a" * 5000)

        # Then
        assert raised.value.code == "invalid_attestation"


class TestCloseFrames:
    @pytest.mark.parametrize(
        "code, expected",
        [
            (1000, 1000),
            (1001, 1001),
            (4000, 4000),
            (1005, 1000),
            (None, 1000),
            (1006, 1011),
            (1015, 1011),
        ],
    )
    def test_codigos_reenviaveis(self, code, expected):
        # Given
        # When
        frame = sendable_close_frame(code, "motivo")

        # Then
        assert frame.code == expected

    def test_motivo_truncado_em_bytes_utf8(self):
        # Given
        reason = "ç" * 100

        # When
        clamped = clamp_close_reason(reason)

        # Then
        assert len(clamped.encode()) <= 123
        assert clamped == "ç" * 61


def _call(call_id: str, user_id: int = 1, api_key_id: int = 1, session_id: str = "s") -> LiveCall:
    return LiveCall(
        call_id=call_id,
        user_id=user_id,
        api_key_id=api_key_id,
        ids=LiveCallIds(session_id, session_id),
    )


class TestLiveCallRegistry:
    def test_limite_por_usuario_e_liberacao_do_slot(self):
        # Given
        registry = LiveCallRegistry()
        for index in range(live_calls.MAX_CALLS_PER_USER):
            registry.begin_create(f"s{index}", 1, CREATED_AT)

        # When
        with pytest.raises(GatewayError) as raised:
            registry.begin_create("extra", 1, CREATED_AT)
        registry.fail_create("s0")
        registry.begin_create("extra", 1, CREATED_AT)

        # Then
        assert raised.value.status == 429
        assert raised.value.code == "live_call_limit_reached"

    def test_limite_global(self, monkeypatch):
        # Given
        monkeypatch.setattr(live_calls, "MAX_CALLS_GLOBAL", 2)
        registry = LiveCallRegistry()
        registry.begin_create("a", 1, CREATED_AT)
        registry.begin_create("b", 2, CREATED_AT)

        # When
        with pytest.raises(GatewayError) as raised:
            registry.begin_create("c", 3, CREATED_AT)

        # Then
        assert raised.value.code == "live_call_limit_reached"

    def test_chamada_concluida_mantem_o_slot_ate_ser_removida(self):
        # Given
        registry = LiveCallRegistry()
        for index in range(live_calls.MAX_CALLS_PER_USER):
            registry.begin_create(f"s{index}", 1, CREATED_AT)
        registry.complete_create(_call("c0", session_id="s0"), CREATED_AT)

        # When
        with pytest.raises(GatewayError):
            registry.begin_create("extra", 1, CREATED_AT)
        registry.remove("c0")
        registry.begin_create("extra", 1, CREATED_AT)

        # Then
        assert registry.get("c0") is None

    def test_chamada_so_e_visivel_para_a_key_criadora(self):
        # Given
        registry = LiveCallRegistry()
        registry.begin_create("s", 1, CREATED_AT)
        registry.complete_create(_call("c", user_id=1, api_key_id=7, session_id="s"), CREATED_AT)

        # When
        own = registry.authorize("c", 1, 7)
        with pytest.raises(GatewayError) as other_key:
            registry.authorize("c", 1, 8)
        with pytest.raises(GatewayError) as other_user:
            registry.authorize("c", 2, 7)

        # Then
        assert own.call_id == "c"
        assert other_key.value.status == other_user.value.status == 404

    def test_um_unico_sideband_por_chamada(self):
        # Given
        registry = LiveCallRegistry()
        registry.begin_create("s", 1, CREATED_AT)
        registry.complete_create(_call("c", session_id="s"), CREATED_AT)
        registry.activate_sideband("c", CREATED_AT)

        # When
        with pytest.raises(GatewayError) as raised:
            registry.activate_sideband("c", CREATED_AT)
        registry.deactivate_sideband("c")
        registry.activate_sideband("c", CREATED_AT)

        # Then
        assert raised.value.status == 409
        assert raised.value.code == "live_sideband_already_connected"

    def test_expira_chamada_sem_sideband_e_sideband_inativo(self, monkeypatch):
        # Given
        now = [1000.0]
        monkeypatch.setattr(live_calls.time, "monotonic", lambda: now[0])
        registry = LiveCallRegistry()
        for name in ("idle", "active"):
            registry.begin_create(f"s-{name}", 1, CREATED_AT)
            registry.complete_create(_call(name, session_id=f"s-{name}"), CREATED_AT)
        registry.activate_sideband("active", CREATED_AT)

        # When
        now[0] += live_calls.AWAIT_SIDEBAND_TIMEOUT_S + 1
        first = registry.purge_expired()
        now[0] += live_calls.SIDEBAND_IDLE_TIMEOUT_S
        second = registry.purge_expired()

        # Then
        assert (first, second) == (1, 1)
        assert registry.get("idle") is None and registry.get("active") is None

    def test_exclusao_remove_chamadas_e_bloqueia_a_conta(self):
        # Given
        registry = LiveCallRegistry()
        registry.begin_create("s", 1, CREATED_AT)
        registry.complete_create(_call("c", session_id="s"), CREATED_AT)
        registry.begin_create("pending", 1, CREATED_AT)

        # When
        registry.begin_user_deletion(1, CREATED_AT)
        during = registry.block_error(1, CREATED_AT)
        registry.finish_user_deletion(1, CREATED_AT, deleted=True)
        after = registry.block_error(1, CREATED_AT)
        recreated = registry.block_error(1, datetime(2027, 1, 1, tzinfo=UTC))

        # Then
        assert registry.get("c") is None
        assert (during.status, after.status) == (409, 410)
        assert recreated is None
        registry.begin_create("new", 2, CREATED_AT)

    def test_exclusao_falha_libera_o_bloqueio(self):
        # Given
        registry = LiveCallRegistry()

        # When
        with pytest.raises(RuntimeError), registry.deleting_user(1, CREATED_AT):
            raise RuntimeError("banco indisponível")

        # Then
        assert registry.block_error(1, CREATED_AT) is None

    async def test_exclusao_cancela_criacao_pendente_e_sinaliza_o_relay(self):
        # Given
        registry = LiveCallRegistry()
        registry.bind_loop(asyncio.get_running_loop())
        registry.begin_create("pending", 1, CREATED_AT)
        task = asyncio.create_task(asyncio.sleep(60))
        registry.track_create("pending", task)
        registry.begin_create("s", 1, CREATED_AT)
        call = _call("c", session_id="s")
        registry.complete_create(call, CREATED_AT)

        # When
        registry.begin_user_deletion(1, CREATED_AT)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # Then
        assert task.cancelled()
        assert call.closed.is_set()

    def test_conclusao_apos_exclusao_devolve_erro_e_libera_a_reserva(self):
        # Given
        registry = LiveCallRegistry()
        registry.begin_create("s", 1, CREATED_AT)
        registry.begin_user_deletion(1, CREATED_AT)

        # When
        error = registry.complete_create(_call("c", session_id="s"), CREATED_AT)

        # Then
        assert error is not None and error.status == 409
        assert registry.get("c") is None
