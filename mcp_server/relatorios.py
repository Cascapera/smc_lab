"""Contas dos relatórios entregues à IA do assinante.

A IA recebe números prontos: modelo de linguagem erra soma em lista longa, e mandar todas
as operações gastaria a conversa inteira. As definições são as mesmas do dashboard: a taxa
de acerto vem de `result_type`; profit factor, payoff e sequências, do sinal do resultado.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from decimal import Decimal
from itertools import combinations

from django.utils import timezone

from trades.analytics import (
    compute_drawdown_series,
    compute_profit_factor_payoff,
    compute_streaks,
)
from trades.models import ResultType, Trade

ZERO = Decimal("0")
DIAS_DA_SEMANA = ("segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo")
# Abaixo disto o grupo pode ser só sorte, e a resposta diz isso à IA.
AMOSTRA_PEQUENA = 20


def _escolha(campo: str) -> Callable[[Trade], str]:
    rotulos = dict(Trade._meta.get_field(campo).choices)
    return lambda t: str(rotulos.get(getattr(t, campo), ""))


def _hora(t: Trade) -> str:
    hora = timezone.localtime(t.executed_at).hour
    return f"{hora:02d}h-{(hora + 1) % 24:02d}h"


# Nome da dimensão para a IA -> como ler o rótulo numa operação. Rótulo vazio (detalhe
# que o assinante não preencheu) fica fora dos agrupamentos.
DIMENSOES: dict[str, Callable[[Trade], str]] = {
    "ativo": lambda t: t.symbol,
    "mercado": _escolha("market"),
    "direcao": _escolha("direction"),
    "horario": _hora,
    "dia_da_semana": lambda t: DIAS_DA_SEMANA[timezone.localtime(t.executed_at).weekday()],
    "setup": _escolha("setup"),
    "gatilho": _escolha("trigger"),
    "tipo_entrada": _escolha("entry_type"),
    "htf": _escolha("high_time_frame"),
    "regiao_htf": _escolha("region_htf"),
    "tendencia": _escolha("trend"),
    "painel_smc": _escolha("smc_panel"),
    "premio_desconto": _escolha("premium_discount"),
    "parcial": _escolha("partial_trade"),
}


def _num(valor) -> float | None:
    return None if valor is None else round(float(valor), 2)


def _metricas(trades: list[Trade]) -> dict:
    total = len(trades)
    ganhos = [t.profit_amount for t in trades if t.profit_amount > 0]
    perdas = [t.profit_amount for t in trades if t.profit_amount < 0]
    soma = sum((t.profit_amount for t in trades), ZERO)
    media_ganho = sum(ganhos, ZERO) / len(ganhos) if ganhos else ZERO
    media_perda = sum(perdas, ZERO) / len(perdas) if perdas else ZERO
    profit_factor, payoff = compute_profit_factor_payoff(
        sum(ganhos, ZERO), sum(perdas, ZERO), media_ganho, media_perda
    )
    vitorias = sum(t.result_type == ResultType.GAIN for t in trades)
    return {
        "operacoes": total,
        "taxa_de_acerto_pct": round(vitorias / total * 100, 1) if total else None,
        "resultado": _num(soma),
        "media_por_operacao": _num(soma / total) if total else None,
        "media_dos_ganhos": _num(media_ganho),
        "media_das_perdas": _num(media_perda),
        "profit_factor": _num(profit_factor),
        "payoff": _num(payoff),
    }


def _resumido(trades: list[Trade]) -> dict:
    m = _metricas(trades)
    campos = (
        "operacoes",
        "taxa_de_acerto_pct",
        "resultado",
        "media_por_operacao",
        "profit_factor",
    )
    return {campo: m[campo] for campo in campos}


def _agrupar(trades: Iterable[Trade], chave: Callable) -> dict:
    grupos = defaultdict(list)
    for t in trades:
        valor = chave(t)
        if valor:
            grupos[valor].append(t)
    return grupos


def _por_dia(trades: list[Trade]) -> dict:
    """Operações por dia local, na ordem em que aconteceram."""
    return _agrupar(trades, lambda t: timezone.localtime(t.executed_at).date())


def _soma(trades: list[Trade]) -> Decimal:
    return sum((t.profit_amount for t in trades), ZERO)


def _drawdown(dias: dict) -> float:
    acumulado, serie = ZERO, []
    for do_dia in dias.values():
        acumulado += _soma(do_dia)
        serie.append({"balance": acumulado})
    return _num(compute_drawdown_series(serie, ZERO)[1])


def avisos_da_amostra(trades: list[Trade]) -> list[str]:
    avisos = []
    if len(trades) < AMOSTRA_PEQUENA:
        avisos.append(
            f"Só {len(trades)} operações: amostra pequena, trate tudo como indício e não como "
            "padrão."
        )
    moedas = sorted({t.currency for t in trades})
    if len(moedas) > 1:
        avisos.append(
            f"Há operações em {', '.join(moedas)} e os valores foram somados sem conversão. "
            "Para números corretos, repita filtrando por moeda."
        )
    incompletas = sum(not t.is_complete for t in trades)
    if incompletas:
        avisos.append(
            f"Operações sem todos os detalhes (setup, gatilho etc.): {incompletas}. Elas não "
            "entram nos agrupamentos do que falta."
        )
    return avisos


def relatorio(trades: list[Trade], agrupar_por: list[str]) -> dict:
    """`trades` em ordem cronológica."""
    dias = _por_dia(trades)
    maior_ganho, maior_perda = compute_streaks(t.profit_amount for t in trades)
    resultados = [t.profit_amount for t in trades]
    saida = {
        "resumo": {
            **_metricas(trades),
            "melhor_operacao": _num(max(resultados)),
            "pior_operacao": _num(min(resultados)),
            "maior_sequencia_de_ganhos": maior_ganho,
            "maior_sequencia_de_perdas": maior_perda,
            "drawdown_maximo": _drawdown(dias),
            "dias_operados": len(dias),
            "dias_positivos": sum(_soma(d) > 0 for d in dias.values()),
        },
        "por_moeda": {m: _num(_soma(g)) for m, g in _agrupar(trades, lambda t: t.currency).items()},
        "por_mes": {
            mes: _resumido(grupo)
            for mes, grupo in _agrupar(
                trades, lambda t: timezone.localtime(t.executed_at).strftime("%Y-%m")
            ).items()
        },
    }
    for dimensao in agrupar_por:
        grupos = _agrupar(trades, DIMENSOES[dimensao])
        linhas = [{"grupo": rotulo, **_resumido(g)} for rotulo, g in grupos.items()]
        saida[f"por_{dimensao}"] = sorted(linhas, key=lambda x: x["resultado"], reverse=True)[:30]
    return saida


def _padroes(trades: list[Trade], minimo: int) -> list[dict]:
    """Todo grupo de uma ou duas características com pelo menos `minimo` operações."""
    rotulos = [{d: ler(t) for d, ler in DIMENSOES.items()} for t in trades]
    padroes = []
    dimensoes = [(d,) for d in DIMENSOES] + list(combinations(DIMENSOES, 2))
    for dims in dimensoes:
        grupos = defaultdict(list)
        for t, r in zip(trades, rotulos):
            valores = tuple(r[d] for d in dims)
            if all(valores):
                grupos[valores].append(t)
        for valores, grupo in grupos.items():
            # Grupo com tudo dentro (ex.: só opera compra) não diferencia nada.
            if minimo <= len(grupo) < len(trades):
                padroes.append({"quando": dict(zip(dims, valores)), **_resumido(grupo)})
    return padroes


def _sem_repetidos(padroes: list[dict], limite: int) -> list[dict]:
    """
    Tira o par que só repete um grupo já listado.

    Se toda operação de FVG foi às 10h, "FVG", "10h" e "FVG às 10h" são o mesmo conjunto e
    ocupariam três lugares da lista.
    """
    vistos, saida = set(), []
    for p in padroes:
        marca = (p["operacoes"], p["resultado"], p["taxa_de_acerto_pct"])
        if marca in vistos:
            continue
        vistos.add(marca)
        saida.append(p)
        if len(saida) == limite:
            break
    return saida


def _comportamento(trades: list[Trade]) -> dict:
    """O que acontece depois de ganhar ou perder, e ao longo do dia."""
    depois_de_ganho, depois_de_perda = [], []
    por_ordem = defaultdict(list)
    dias = _por_dia(trades)
    for do_dia in dias.values():
        for i, t in enumerate(do_dia):
            por_ordem[str(i + 1) if i < 4 else "5 ou mais"].append(t)
            if i and do_dia[i - 1].profit_amount > 0:
                depois_de_ganho.append(t)
            elif i and do_dia[i - 1].profit_amount < 0:
                depois_de_perda.append(t)

    positivos = [len(d) for d in dias.values() if _soma(d) > 0]
    negativos = [len(d) for d in dias.values() if _soma(d) < 0]

    def media(valores):
        return round(sum(valores) / len(valores), 1) if valores else None

    def extremo(escolher):
        dia = escolher(dias, key=lambda d: _soma(dias[d]))
        return {
            "data": dia.isoformat(),
            "resultado": _num(_soma(dias[dia])),
            "operacoes": len(dias[dia]),
        }

    return {
        "logo_depois_de_um_ganho_no_mesmo_dia": _resumido(depois_de_ganho),
        "logo_depois_de_uma_perda_no_mesmo_dia": _resumido(depois_de_perda),
        "por_ordem_da_operacao_no_dia": {o: _resumido(g) for o, g in por_ordem.items()},
        "operacoes_por_dia_em_dias_positivos": media(positivos),
        "operacoes_por_dia_em_dias_negativos": media(negativos),
        "melhor_dia": extremo(max),
        "pior_dia": extremo(min),
    }


def padroes(trades: list[Trade], minimo: int, limite: int = 10) -> dict:
    """`trades` em ordem cronológica."""
    todos = _padroes(trades, minimo)
    # Os grupos de uma característica vêm antes no empate: são os mais simples de seguir.
    positivos = sorted(
        (p for p in todos if p["resultado"] > 0), key=lambda p: (-p["resultado"], len(p["quando"]))
    )
    negativos = sorted(
        (p for p in todos if p["resultado"] < 0), key=lambda p: (p["resultado"], len(p["quando"]))
    )
    return {
        "base": _metricas(trades),
        "minimo_de_operacoes_por_padrao": minimo,
        "padroes_positivos": _sem_repetidos(positivos, limite),
        "padroes_negativos": _sem_repetidos(negativos, limite),
        "comportamento": _comportamento(trades),
    }
