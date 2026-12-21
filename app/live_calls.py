"""Estado em memória das chamadas GPT-Live (criação, sideband e exclusão de conta).

Nada é persistido: o estado vive na instância que criou a chamada e o
sideband precisa chegar a essa mesma instância. O registro é protegido por
``threading.Lock`` porque a exclusão de conta roda em threadpool (rotas
síncronas) enquanto as rotas Live rodam no event loop.

Ciclo de vida:

- ``begin_create`` reserva um slot atômico (8 por usuário, 256 globais);
- ``complete_create`` registra a chamada; sem sideband ela expira em 2 min;
- ``activate_sideband`` marca o relay; o fim do relay remove o estado;
- a exclusão de conta cancela criações pendentes, encerra relays e deixa um
  bloqueio temporário contra requisições que já tinham autenticado.
"""

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .gateway_errors import GatewayError
from .live import LiveCallIds

MAX_CALLS_PER_USER = 8
MAX_CALLS_GLOBAL = 256
AWAIT_SIDEBAND_TIMEOUT_S = 2 * 60
SIDEBAND_IDLE_TIMEOUT_S = 24 * 60 * 60
USER_TOMBSTONE_RETENTION_S = 24 * 60 * 60


@dataclass
class LiveCall:
    """Chamada criada e ainda não encerrada."""

    call_id: str
    user_id: int
    api_key_id: int
    ids: LiveCallIds
    attestation: str = ""
    sideband_active: bool = False
    last_seen_at: float = field(default_factory=time.monotonic)
    closed: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class _Reservation:
    user_id: int
    task: "asyncio.Task[Any] | None" = None


def _gateway_error(status: int, message: str, error_type: str, code: str) -> GatewayError:
    return GatewayError(status, message, error_type, code)


def _deleting_error() -> GatewayError:
    return _gateway_error(
        409,
        "A conta está sendo excluída; operação GPT-Live recusada.",
        "invalid_request_error",
        "account_deletion_in_progress",
    )


def _deleted_error() -> GatewayError:
    return _gateway_error(
        410,
        "A conta foi excluída; operação GPT-Live recusada.",
        "invalid_request_error",
        "account_deleted",
    )


def _call_not_found_error() -> GatewayError:
    return _gateway_error(
        404, "Chamada GPT-Live não encontrada.", "invalid_request_error", "live_call_not_found"
    )


class LiveCallRegistry:
    """Reservas, chamadas ativas e bloqueios por exclusão de conta."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._calls: dict[str, LiveCall] = {}
        self._reservations: dict[str, _Reservation] = {}
        self._user_counts: dict[int, int] = {}
        self._deleting: set[tuple[int, datetime]] = set()
        self._deleted: dict[tuple[int, datetime], float] = {}

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Registra o event loop onde vivem os relays, para encerrá-los de outras threads."""
        self._loop = loop

    def _run_in_loop(self, callback: Callable[[], None]) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            callback()
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            callback()
        else:
            loop.call_soon_threadsafe(callback)

    def _block_error_locked(self, identity: tuple[int, datetime]) -> GatewayError | None:
        if identity in self._deleting:
            return _deleting_error()
        deleted_at = self._deleted.get(identity)
        if deleted_at is not None and time.monotonic() - deleted_at <= USER_TOMBSTONE_RETENTION_S:
            return _deleted_error()
        return None

    def block_error(self, user_id: int, user_created_at: datetime) -> GatewayError | None:
        """Erro 409/410 quando a conta está sendo (ou foi) excluída."""
        with self._lock:
            return self._block_error_locked((user_id, user_created_at))

    def _release_reservation_locked(self, session_id: str) -> _Reservation | None:
        reservation = self._reservations.pop(session_id, None)
        if reservation is not None:
            self._decrement_user_locked(reservation.user_id)
        return reservation

    def _decrement_user_locked(self, user_id: int) -> None:
        remaining = self._user_counts.get(user_id, 0) - 1
        if remaining > 0:
            self._user_counts[user_id] = remaining
        else:
            self._user_counts.pop(user_id, None)

    def _total_locked(self) -> int:
        return sum(self._user_counts.values())

    def begin_create(self, session_id: str, user_id: int, user_created_at: datetime) -> None:
        """Reserva um slot de criação (429 acima dos tetos, 409/410 em exclusão)."""
        with self._lock:
            if (blocked := self._block_error_locked((user_id, user_created_at))) is not None:
                raise blocked
            if (
                self._total_locked() >= MAX_CALLS_GLOBAL
                or self._user_counts.get(user_id, 0) >= MAX_CALLS_PER_USER
            ):
                raise _gateway_error(
                    429,
                    "Limite de chamadas GPT-Live ativas atingido para esta conta.",
                    "rate_limit_error",
                    "live_call_limit_reached",
                )
            self._reservations[session_id] = _Reservation(user_id)
            self._user_counts[user_id] = self._user_counts.get(user_id, 0) + 1

    def track_create(self, session_id: str, task: "asyncio.Task[Any]") -> None:
        """Associa a tarefa de criação, cancelável pela exclusão da conta."""
        with self._lock:
            reservation = self._reservations.get(session_id)
            if reservation is not None:
                reservation.task = task
                return
        self._run_in_loop(task.cancel)

    def fail_create(self, session_id: str) -> None:
        """Libera o slot de uma criação que falhou ou foi cancelada."""
        with self._lock:
            self._release_reservation_locked(session_id)

    def complete_create(self, call: LiveCall, user_created_at: datetime) -> GatewayError | None:
        """Converte a reserva em chamada ativa; devolve erro se a conta foi excluída."""
        with self._lock:
            reservation = self._reservations.get(call.ids.session_id)
            if reservation is None:
                return self._block_error_locked((call.user_id, user_created_at)) or _gateway_error(
                    500, "reserva GPT-Live não encontrada", "server_error", "internal_error"
                )
            if (blocked := self._block_error_locked((call.user_id, user_created_at))) is not None:
                self._release_reservation_locked(call.ids.session_id)
                return blocked
            reservation.task = None
            call.last_seen_at = time.monotonic()
            self._calls[call.call_id] = call
            self._reservations.pop(call.ids.session_id)
            return None

    def get(self, call_id: str) -> LiveCall | None:
        with self._lock:
            return self._calls.get(call_id)

    def authorize(self, call_id: str, user_id: int, api_key_id: int) -> LiveCall:
        """Devolve a chamada só para a key que a criou (404 para qualquer outra)."""
        call = self.get(call_id)
        if call is None or call.user_id != user_id or call.api_key_id != api_key_id:
            raise _call_not_found_error()
        return call

    def activate_sideband(self, call_id: str, user_created_at: datetime) -> LiveCall:
        """Marca o sideband como ativo; só um relay por chamada."""
        with self._lock:
            call = self._calls.get(call_id)
            if call is None:
                raise _call_not_found_error()
            if call.sideband_active:
                raise _gateway_error(
                    409,
                    "A chamada GPT-Live já possui um sideband ativo.",
                    "invalid_request_error",
                    "live_sideband_already_connected",
                )
            if (blocked := self._block_error_locked((call.user_id, user_created_at))) is not None:
                raise blocked
            call.sideband_active = True
            call.last_seen_at = time.monotonic()
            return call

    def deactivate_sideband(self, call_id: str) -> None:
        with self._lock:
            call = self._calls.get(call_id)
            if call is not None:
                call.sideband_active = False
                call.last_seen_at = time.monotonic()

    def touch(self, call_id: str) -> None:
        with self._lock:
            call = self._calls.get(call_id)
            if call is not None:
                call.last_seen_at = time.monotonic()

    def _remove_locked(self, call_id: str) -> LiveCall | None:
        call = self._calls.pop(call_id, None)
        if call is not None:
            call.sideband_active = False
            self._decrement_user_locked(call.user_id)
        return call

    def remove(self, call_id: str) -> None:
        """Remove a chamada, libera o slot e sinaliza o encerramento do relay."""
        with self._lock:
            call = self._remove_locked(call_id)
        if call is not None:
            self._run_in_loop(call.closed.set)

    def purge_expired(self) -> int:
        """Remove chamadas sem sideband há 2 min ou inativas há 24h."""
        now = time.monotonic()
        expired: list[LiveCall] = []
        with self._lock:
            for identity, deleted_at in list(self._deleted.items()):
                if now - deleted_at > USER_TOMBSTONE_RETENTION_S:
                    del self._deleted[identity]
            for call_id, call in list(self._calls.items()):
                timeout = (
                    SIDEBAND_IDLE_TIMEOUT_S if call.sideband_active else AWAIT_SIDEBAND_TIMEOUT_S
                )
                if now - call.last_seen_at > timeout and (removed := self._remove_locked(call_id)):
                    expired.append(removed)
        for call in expired:
            self._run_in_loop(call.closed.set)
        return len(expired)

    def begin_user_deletion(self, user_id: int, user_created_at: datetime) -> None:
        """Bloqueia novas operações da conta e derruba chamadas e criações pendentes."""
        identity = (user_id, user_created_at)
        closing: list[LiveCall] = []
        tasks: list[asyncio.Task[Any]] = []
        with self._lock:
            self._deleting.add(identity)
            for call_id, call in list(self._calls.items()):
                if call.user_id == user_id and (removed := self._remove_locked(call_id)):
                    closing.append(removed)
            for session_id, reservation in list(self._reservations.items()):
                if reservation.user_id == user_id:
                    self._release_reservation_locked(session_id)
                    if reservation.task is not None:
                        tasks.append(reservation.task)
        for call in closing:
            self._run_in_loop(call.closed.set)
        for task in tasks:
            self._run_in_loop(task.cancel)

    def finish_user_deletion(self, user_id: int, user_created_at: datetime, deleted: bool) -> None:
        identity = (user_id, user_created_at)
        with self._lock:
            self._deleting.discard(identity)
            if deleted:
                self._deleted[identity] = time.monotonic()

    @contextmanager
    def deleting_user(self, user_id: int, user_created_at: datetime) -> Iterator[None]:
        """Envolve a exclusão da conta: bloqueia o usuário e registra o resultado."""
        self.begin_user_deletion(user_id, user_created_at)
        deleted = False
        try:
            yield
            deleted = True
        finally:
            self.finish_user_deletion(user_id, user_created_at, deleted)


async def purge_live_calls(registry: LiveCallRegistry, interval_s: float = 60.0) -> None:
    """Remove periodicamente chamadas expiradas enquanto o app estiver ativo."""
    while True:
        await asyncio.sleep(interval_s)
        registry.purge_expired()
