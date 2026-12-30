"""
Termômetros de 60 minutos (swing) e diário (position).

Nada é coletado aqui: os dois saem do que a coleta de 5 minutos já gravou em
`MacroScore` e, para EWZ e DXY, em `MacroVariation`.

Cada leitura guarda a variação DO DIA dos ativos, que recomeça a cada pregão.
Por isso a última leitura da hora seria quase igual ao termômetro de 5 minutos;
o que diferencia os tempos é a média de uma janela do tamanho da operação.

Só entram leituras do pregão regular de NY. Fora dele a coleta não falha, mas
metade dos ativos passa a mostrar o after-hours: nos 216 pregões medidos até
11/12/2026, a pontuação mudou 5,9 pontos em média nas duas horas seguintes ao
fechamento e trocou de sinal em 36. Em feriado e no domingo à noite, os números
são do pregão anterior.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from functools import lru_cache, reduce
from operator import or_
from statistics import fmean
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone

from macro.models import MacroScore, MacroVariation

SESSENTA_MIN = "60min"
DIARIO = "diario"

PONTOS_DO_FLUXO = 40  # o mesmo do termômetro de 5 minutos
HORAS_DO_PONTEIRO = 14  # dois pregões: cada um ocupa 7 horas cheias ou parciais
PREGOES_DO_PONTEIRO = 5
PREGOES_DOS_ATIVOS = {SESSENTA_MIN: 5, DIARIO: 20}

# 40 horas são quase 6 pregões de 7 horas; o meio pregão ocupa só 4.
PREGOES_PARA_AS_HORAS = 7
# Pregões a mais na busca, para cobrir dias em que a coleta ficou parada.
FOLGA_DE_PREGOES = 5

NOVA_YORK = ZoneInfo("America/New_York")
ABERTURA = time(9, 30)
# A última leitura que ainda é do pregão. Depois do fechamento o EWZ passa a
# mostrar o after-hours: em 10/12/2026 foi de -3,27% para -0,30% em uma hora.
ULTIMA_LEITURA = time(15, 55)
ULTIMA_LEITURA_MEIO_PREGAO = time(12, 55)
# O ciclo das 15:55 leva alguns minutos para ser gravado.
ESPERA_DA_GRAVACAO = timedelta(minutes=15)


def _enesimo(ano: int, mes: int, dia_da_semana: int, n: int) -> date:
    """O n-ésimo dia da semana do mês (segunda = 0)."""
    primeiro = date(ano, mes, 1)
    return primeiro + timedelta(days=(dia_da_semana - primeiro.weekday()) % 7 + 7 * (n - 1))


def _observado(dia: date) -> date:
    """Feriado de data fixa: sábado passa para sexta, domingo para segunda."""
    return dia + timedelta(days={5: -1, 6: 1}.get(dia.weekday(), 0))


def _pascoa(ano: int) -> date:
    """Domingo de Páscoa no calendário gregoriano (algoritmo de Butcher)."""
    a, b, c = ano % 19, ano // 100, ano % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    mes, dia = divmod(h + k - 7 * m + 114, 31)
    return date(ano, mes, dia + 1)


@lru_cache(maxsize=8)
def feriados_ny(ano: int) -> frozenset[date]:
    """Dias úteis sem pregão em NY. Nesses dias o EWZ repete o número do anterior."""
    ano_novo = date(ano, 1, 1)
    feriados = {
        _enesimo(ano, 1, 0, 3),  # Martin Luther King
        _enesimo(ano, 2, 0, 3),  # Presidents' Day
        _pascoa(ano) - timedelta(days=2),  # Sexta-feira Santa
        _enesimo(ano, 6, 0, 1) - timedelta(days=7),  # Memorial Day: última segunda de maio
        _observado(date(ano, 6, 19)),
        _observado(date(ano, 7, 4)),
        _enesimo(ano, 9, 0, 1),  # Labor Day
        _enesimo(ano, 11, 3, 4),  # Thanksgiving
        _observado(date(ano, 12, 25)),
    }
    # A bolsa não antecipa o Ano-Novo que cai no sábado.
    if ano_novo.weekday() != 5:
        feriados.add(_observado(ano_novo))
    return frozenset(feriados)


def _meio_pregao(dia: date) -> bool:
    """Dias em que NY fecha às 13h: sexta do Thanksgiving, 3 de julho e 24 de dezembro."""
    return (dia.month, dia.day) in {(7, 3), (12, 24)} or dia == _enesimo(
        dia.year, 11, 3, 4
    ) + timedelta(days=1)


def _pregoes(agora: datetime) -> Iterator[tuple[datetime, datetime]]:
    """(abertura, última leitura) dos pregões já abertos, do mais novo ao mais antigo."""
    dia = agora.astimezone(NOVA_YORK).date()
    while True:
        if dia.weekday() < 5 and dia not in feriados_ny(dia.year):
            fim = ULTIMA_LEITURA_MEIO_PREGAO if _meio_pregao(dia) else ULTIMA_LEITURA
            abertura = datetime.combine(dia, ABERTURA, NOVA_YORK)
            if abertura < agora:
                yield abertura, datetime.combine(dia, fim, NOVA_YORK)
        dia -= timedelta(days=1)


def _janelas(agora: datetime, quantos: int, so_fechados: bool) -> list[tuple[datetime, datetime]]:
    janelas = []
    for abertura, fim in _pregoes(agora):
        if so_fechados and fim + ESPERA_DA_GRAVACAO > agora:
            continue
        janelas.append((abertura, fim))
        if len(janelas) == quantos + FOLGA_DE_PREGOES:
            return janelas
    return janelas


def _ultima_por_pregao(linhas, janelas) -> list[tuple]:
    """
    Última linha de cada pregão, em ordem cronológica.

    `linhas` são tuplas que começam pelo horário e já vêm em ordem crescente.
    """
    dias = {abertura.date() for abertura, _ in janelas}
    por_dia = {}
    for linha in linhas:
        dia = linha[0].astimezone(NOVA_YORK).date()
        if dia in dias:
            por_dia[dia] = linha
    return [por_dia[dia] for dia in sorted(por_dia)]


def _so_o_fim(janelas, limite: datetime) -> list[tuple[datetime, datetime]]:
    """
    A última hora de cada pregão (ou a última até `limite`, no que está em andamento).

    É tudo de que o fechamento precisa, e evita ler as 78 leituras de cada dia.
    Pregão sem coleta nessa hora fica de fora: não há fechamento para mostrar.
    """
    return [
        (max(abertura, min(fim, limite) - timedelta(hours=1)), fim) for abertura, fim in janelas
    ]


def _filtro(janelas) -> Q:
    """
    Leituras dentro das janelas, que vêm da mais nova para a mais antiga.

    O intervalo geral parece redundante, mas sem ele o banco pode varrer o
    histórico inteiro, que nunca é apagado.
    """
    tudo = Q(measurement_time__range=(janelas[-1][0], janelas[0][1]))
    return tudo & reduce(or_, (Q(measurement_time__range=janela) for janela in janelas))


def _acumulado(ativo_id: int, quantos: int, janelas, antes_de: datetime) -> dict | None:
    """Variação composta dos últimos pregões com coleta de verdade do ativo."""
    linhas = (
        MacroVariation.objects.filter(
            _filtro(_so_o_fim(janelas, antes_de)),
            asset_id=ativo_id,
            status="ok",
            variation_decimal__isnull=False,
            measurement_time__lt=antes_de,
        )
        .order_by("measurement_time")
        .values_list("measurement_time", "variation_decimal")
    )
    fechamentos = _ultima_por_pregao(linhas, janelas)[-quantos:]
    if not fechamentos:
        return None
    fator = 1.0
    for _, variacao in fechamentos:
        fator *= 1 + variacao
    return {"variation_decimal": fator - 1, "sessions": len(fechamentos)}


def _pontos_por_hora(hora_atual: datetime) -> list[tuple[datetime, float, float]]:
    """(hora, média da pontuação, média da soma) das últimas horas de pregão já fechadas."""
    horas = max(HORAS_DO_PONTEIRO, PONTOS_DO_FLUXO)
    janelas = _janelas(hora_atual, PREGOES_PARA_AS_HORAS, so_fechados=False)
    linhas = MacroScore.objects.filter(
        _filtro(janelas), measurement_time__lt=hora_atual
    ).values_list("measurement_time", "total_score", "variation_sum")
    por_hora: dict[datetime, list] = {}
    for momento, pontuacao, soma in linhas:
        hora = momento.replace(minute=0, second=0, microsecond=0)
        por_hora.setdefault(hora, []).append((pontuacao, soma))
    return [
        (hora, fmean(p for p, _ in por_hora[hora]), fmean(s for _, s in por_hora[hora]))
        for hora in sorted(por_hora)[-horas:]
    ]


def _pontos_por_pregao(agora: datetime) -> list[tuple[datetime, int, float]]:
    """(horário, pontuação, soma) no fechamento dos últimos pregões encerrados."""
    quantos = max(PREGOES_DO_PONTEIRO, PONTOS_DO_FLUXO)
    janelas = _janelas(agora, quantos, so_fechados=True)
    linhas = (
        MacroScore.objects.filter(_filtro(_so_o_fim(janelas, agora)))
        .order_by("measurement_time")
        .values_list("measurement_time", "total_score", "variation_sum")
    )
    return _ultima_por_pregao(linhas, janelas)[-quantos:]


def montar_horizonte(tempo: str, ativos: dict[str, int], agora: datetime | None = None) -> dict:
    """
    Ponteiro, fluxo e ativos visíveis de um dos tempos.

    `ativos` é {rótulo: id} e vem de quem chama, que é quem sabe quais ativos o
    assinante pode ver.
    """
    agora = agora or timezone.now()
    quantos = PREGOES_DOS_ATIVOS[tempo]
    if tempo == SESSENTA_MIN:
        limite = agora.replace(minute=0, second=0, microsecond=0)
        pontos = _pontos_por_hora(limite)
        do_ponteiro = pontos[-HORAS_DO_PONTEIRO:]
        # O pregão em andamento entra: este tempo anda de hora em hora.
        janelas = _janelas(limite, quantos, so_fechados=False)
    else:
        limite = agora
        pontos = _pontos_por_pregao(agora)
        do_ponteiro = pontos[-PREGOES_DO_PONTEIRO:]
        janelas = _janelas(agora, quantos, so_fechados=True)

    return {
        "timeframe": tempo,
        "score": round(fmean(p[1] for p in do_ponteiro), 2) if do_ponteiro else None,
        "flow": [
            {"measurement_time": momento, "variation_sum": soma}
            for momento, _, soma in pontos[-PONTOS_DO_FLUXO:]
        ],
        "tickers": {
            rotulo: _acumulado(ativo_id, quantos, janelas, limite)
            for rotulo, ativo_id in ativos.items()
        },
    }
