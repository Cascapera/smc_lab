"""
Replay dos termômetros: o painel como ele estava em um dia e hora passados.

A regra que não pode quebrar é não mostrar o futuro. Uma medição das 14:00 só
fica gravada um ou dois minutos depois, e é a partir daí que ela aparece aqui
(`created_at`), como apareceu no painel naquele dia.

EWZ e DXY ficam de fora: `MacroVariation` só guarda os últimos 90 dias.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.core.cache import cache
from django.db.models import Min
from django.utils import timezone

from macro.models import MacroScore
from macro.services.horizontes import (
    DIARIO,
    NOVA_YORK,
    PONTOS_DO_FLUXO,
    SESSENTA_MIN,
    abertura_do_ultimo_pregao,
    dia_de_pregao,
    montar_horizonte,
)
from macro.services.utils import is_market_closed

PASSO = timedelta(minutes=5)
# Em dia normal a medição mais nova tem no máximo uns 8 minutos.
IDADE_QUE_INDICA_FALHA = timedelta(minutes=12)
CACHE_SEGUNDOS = 120


def _de_5_em_5(momento: datetime) -> datetime:
    return momento.replace(minute=momento.minute // 5 * 5, second=0, microsecond=0)


def _brasilia(momento: datetime) -> str:
    """Horário de Brasília sem fuso: o relógio da página trabalha só com ele."""
    return timezone.localtime(momento).strftime("%Y-%m-%dT%H:%M:%S")


def _intraday(em: datetime) -> dict:
    medicoes = list(
        MacroScore.objects.filter(measurement_time__lte=em, created_at__lte=em)
        .order_by("-measurement_time")
        .values("measurement_time", "total_score", "variation_sum")[:PONTOS_DO_FLUXO]
    )
    return {
        "score": medicoes[0]["total_score"] if medicoes else None,
        "flow": [
            {"measurement_time": m["measurement_time"], "variation_sum": m["variation_sum"]}
            for m in reversed(medicoes)
        ],
    }


def _horizonte(tempo: str, em: datetime) -> dict:
    """60 min e diário só mudam em múltiplos de 5 minutos, então o cache vale por passo."""
    passo = _de_5_em_5(em)
    chave = f"macro:replay:{tempo}:{passo.timestamp():.0f}"
    dados = cache.get(chave)
    if dados is None:
        completo = montar_horizonte(tempo, {}, passo, so_gravadas=True)
        dados = {"score": completo["score"], "flow": completo["flow"]}
        cache.set(chave, dados, CACHE_SEGUNDOS)
    return dados


def _proxima_mudanca(em: datetime) -> datetime:
    """
    Quando a página deve consultar de novo.

    É a gravação da próxima medição ou o próximo múltiplo de 5 minutos, em que a
    hora e o pregão fecham. Só o horário sai daqui, nunca o valor.
    """
    proximo_passo = _de_5_em_5(em) + PASSO
    gravacao = MacroScore.objects.filter(
        measurement_time__gt=em - timedelta(hours=1),
        measurement_time__lte=proximo_passo,
        created_at__gt=em,
    ).aggregate(primeira=Min("created_at"))["primeira"]
    if gravacao is None:
        return proximo_passo
    # Para cima: a página trabalha em segundos e chegaria antes da gravação.
    return min(proximo_passo, gravacao.replace(microsecond=0) + timedelta(seconds=1))


def _aviso(em: datetime, flow: list[dict]) -> str:
    if not flow:
        return "Ainda não havia medições nesta data."
    if is_market_closed(em):
        return "Fim de semana: a coleta para de sexta às 19h a domingo às 19h."
    ultima = flow[-1]["measurement_time"]
    if em - ultima > IDADE_QUE_INDICA_FALHA:
        quando = timezone.localtime(ultima).strftime("%d/%m às %H:%M")
        return f"Sem medições novas neste horário. A última é de {quando}."
    dia = em.astimezone(NOVA_YORK).date()
    if dia.weekday() < 5 and not dia_de_pregao(dia):
        return "Feriado em Nova York: o 60 min e o diário não andam hoje."
    return ""


def montar_replay(em: datetime) -> dict:
    """Os três termômetros como estavam em `em`. Horário futuro vira agora."""
    em = min(em, timezone.now())
    intraday = _intraday(em)
    return {
        "em": _brasilia(em),
        "proxima": _brasilia(_proxima_mudanca(em)),
        "aviso": _aviso(em, intraday["flow"]),
        "termometros": {
            "5min": intraday,
            SESSENTA_MIN: _horizonte(SESSENTA_MIN, em),
            DIARIO: _horizonte(DIARIO, em),
        },
    }


def limites_do_replay() -> dict[str, str]:
    """Primeira medição, agora e por onde começar: a abertura do último pregão encerrado."""
    agora = timezone.now()
    primeira = MacroScore.objects.aggregate(primeira=Min("measurement_time"))["primeira"] or agora
    return {
        "minimo": _brasilia(primeira),
        "agora": _brasilia(agora),
        "inicio": _brasilia(max(primeira, abertura_do_ultimo_pregao(agora))),
    }
