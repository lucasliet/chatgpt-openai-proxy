"""Headers de cota que o Codex lê de ``/v1/responses`` para montar o ``/status``."""

import math

from .subscription_models import LimitWindow, SubscriptionResult


def codex_quota_headers(result: SubscriptionResult | None, now: float) -> dict[str, str]:
    """Traduz a cota da assinatura para a família ``x-codex-*``.

    Sem leitura disponível devolve um dict vazio: cota desconhecida nunca vira
    zero. ``now`` é o horário Unix usado para descartar janelas já renovadas.
    """
    if result is None or result.usage is None or result.usage.rate_limit is None:
        return {}
    limits = result.usage.rate_limit
    fetched_at = result.fetched_at.timestamp()
    return {
        **_window_headers("primary", limits.primary_window, fetched_at, now),
        **_window_headers("secondary", limits.secondary_window, fetched_at, now),
    }


def _window_headers(
    slot: str, window: LimitWindow | None, fetched_at: float, now: float
) -> dict[str, str]:
    if window is None:
        return {}
    reset_at = _reset_timestamp(window, fetched_at)
    if reset_at is not None and reset_at <= now:
        return {}
    prefix = f"x-codex-{slot}"
    headers = {
        f"{prefix}-used-percent": str(window.used_percent),
        f"{prefix}-window-minutes": str(math.ceil(window.limit_window_seconds / 60)),
    }
    if reset_at is not None:
        headers[f"{prefix}-reset-at"] = str(reset_at)
    return headers


def _reset_timestamp(window: LimitWindow, fetched_at: float) -> int | None:
    if window.reset_at is not None:
        return window.reset_at
    if window.reset_after_seconds is not None:
        return int(fetched_at) + window.reset_after_seconds
    return None
