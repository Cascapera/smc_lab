from django.contrib import messages
from django.core.cache import cache
from django.http import Http404, JsonResponse
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET
from django.views.generic import TemplateView

from accounts.mixins import PlanRequiredMixin, plan_required_api
from accounts.models import Plan
from macro.models import MacroAsset, MacroScore, MacroVariation
from macro.services.horizontes import DIARIO, SESSENTA_MIN, montar_horizonte
from macro.services.replay import limites_do_replay, montar_replay

INTRADAY = "5min"

# Os termômetros do painel, na ordem em que aparecem na página.
TERMOMETROS = {
    INTRADAY: {
        "titulo": "Intraday · 5 min",
        "resumo": "Última leitura. O fluxo mostra as últimas 40 marcações de 5 minutos.",
        "ativos": "no dia",
    },
    SESSENTA_MIN: {
        "titulo": "Swing · 60 min",
        "resumo": "Última leitura da última hora fechada do pregão de NY. O fluxo mostra as últimas 40.",
        "ativos": "últimos 5 pregões",
    },
    DIARIO: {
        "titulo": "Position · Diário",
        "resumo": "Última leitura do último pregão de NY encerrado. O fluxo mostra os últimos 40.",
        "ativos": "últimos 20 pregões",
    },
}

# Cada aba aberta consulta uma vez por minuto; o cálculo é igual para todas.
HORIZONTE_CACHE_SEGUNDOS = 120

# Únicos ativos que o assinante pode ver, com os nomes pelos quais o painel os
# encontra. Os demais formam a pontuação e são segredo do negócio: não podem sair
# nem no JSON, que qualquer um lê no navegador.
ATIVOS_VISIVEIS = {
    "EWZ": ("ewz", "msci brazil"),
    "DXY": ("dxy", "dollar index", "índice dólar", "indice dolar"),
}


def rotulo_visivel(nome: str) -> str | None:
    """`EWZ` ou `DXY`; None para os ativos que não podem aparecer."""
    for rotulo, trechos in ATIVOS_VISIVEIS.items():
        if any(trecho in nome.lower() for trecho in trechos):
            return rotulo
    return None


def _parse_limit(request, default=50, max_limit=500):
    try:
        val = int(request.GET.get("limit", default))
    except (TypeError, ValueError):
        return default
    return max(1, min(val, max_limit))


class SinceInvalido(Exception):
    """`?since` que o cliente mandou não é uma data utilizável."""


def _parse_since(request):
    """
    Converte `?since` para datetime.

    `parse_datetime("2025-02-30T10:00:00")` levanta ValueError (dia 30 de
    fevereiro não existe) e a API respondia 500 para um erro do cliente.
    Datetime sem fuso também gerava RuntimeWarning e era interpretado no fuso
    local, silenciosamente.
    """
    raw = request.GET.get("since")
    if not raw:
        return None
    try:
        dt = parse_datetime(raw)
    except ValueError as exc:
        raise SinceInvalido(str(exc)) from exc
    if dt is None:
        raise SinceInvalido("formato de data não reconhecido")
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _idade_do_dado(variacao) -> int:
    """
    Há quantos minutos é o número exibido.

    Quando a coleta falha, o painel repete o último valor conhecido. Sem esta
    informação, dado de horas atrás aparecia com a mesma cara de dado do
    minuto — o assinante não tinha como saber.
    """
    if variacao.status != "fallback":
        return 0
    marcador = variacao.block_reason or ""
    if marcador.startswith("last_known:") and marcador.endswith("min"):
        try:
            return int(marcador[len("last_known:") : -len("min")])
        except ValueError:
            return 0
    return 0


def score_como_dict(s) -> dict:
    return {
        "measurement_time": s.measurement_time,
        "total_score": s.total_score,
        "variation_sum": s.variation_sum,
    }


def painel_visivel(leituras: int = 40) -> dict:
    """
    Últimas pontuações e a variação dos ativos visíveis, para o app e o conector de IA.

    O filtro por `ATIVOS_VISIVEIS` fica aqui para nenhum dos dois poder esquecê-lo.
    """
    ultimo = MacroVariation.objects.order_by("-measurement_time").first()
    ciclo = (
        MacroVariation.objects.filter(measurement_time=ultimo.measurement_time).select_related(
            "asset"
        )
        if ultimo
        else []
    )
    variacoes = {}
    for v in ciclo:
        variacoes.setdefault(rotulo_visivel(v.asset.name), v)
    return {
        "scores": [
            score_como_dict(s) for s in MacroScore.objects.order_by("-measurement_time")[:leituras]
        ],
        "variations": [
            {
                "asset": rotulo,
                "variation_text": variacoes[rotulo].variation_text,
                "variation_decimal": variacoes[rotulo].variation_decimal,
            }
            for rotulo in ATIVOS_VISIVEIS
            if rotulo in variacoes
        ],
    }


def variacao_como_dict(v) -> dict:
    return {
        "asset": v.asset.name,
        "category": v.asset.category,
        "source_key": v.asset.source_key,
        "measurement_time": v.measurement_time,
        "variation_text": v.variation_text,
        "variation_decimal": v.variation_decimal,
        "status": v.status,
        "block_reason": v.block_reason,
        "market_phase": v.market_phase,
        # Minutos entre a coleta e a origem real do numero. Zero quando o
        # dado e do proprio ciclo; maior quando veio de fallback.
        "idade_minutos": _idade_do_dado(v),
    }


@require_GET
@plan_required_api(Plan.BASIC)
def latest_scores(request):
    limit = _parse_limit(request, default=100)
    qs = MacroScore.objects.order_by("-measurement_time")[:limit]
    data = [score_como_dict(s) for s in qs]
    return JsonResponse({"results": data})


@require_GET
@plan_required_api(Plan.BASIC)
def latest_variations(request):
    limit = _parse_limit(request, default=200)
    try:
        since = _parse_since(request)
    except SinceInvalido as exc:
        return JsonResponse({"detail": f"Parâmetro 'since' inválido: {exc}"}, status=400)
    visiveis = [a.pk for a in MacroAsset.objects.all() if rotulo_visivel(a.name)]
    qs = (
        MacroVariation.objects.filter(asset__in=visiveis)
        .select_related("asset")
        .order_by("-measurement_time")
    )
    if since:
        qs = qs.filter(measurement_time__gte=since)
    qs = qs[:limit]
    data = [variacao_como_dict(v) for v in qs]
    return JsonResponse({"results": data})


def _ids_visiveis() -> dict[str, int]:
    """{rótulo: id} dos ativos que o assinante pode ver."""
    ids: dict[str, int] = {}
    for ativo in MacroAsset.objects.filter(active=True).order_by("pk"):
        rotulo = rotulo_visivel(ativo.name)
        if rotulo:
            ids.setdefault(rotulo, ativo.pk)
    return ids


@require_GET
@plan_required_api(Plan.BASIC)
def horizonte(request, tempo):
    """Termômetro de 60 minutos ou diário, montado com o que a coleta já gravou."""
    if tempo not in (SESSENTA_MIN, DIARIO):
        return JsonResponse({"detail": "Tempo desconhecido."}, status=404)
    chave = f"macro:horizonte:{tempo}"
    dados = cache.get(chave)
    if dados is None:
        dados = montar_horizonte(tempo, _ids_visiveis())
        cache.set(chave, dados, HORIZONTE_CACHE_SEGUNDOS)
    return JsonResponse(dados)


@require_GET
@plan_required_api(Plan.PREMIUM)
def replay_dados(request):
    """Os termômetros como estavam em `?em=`, no horário de Brasília."""
    try:
        em = parse_datetime(request.GET.get("em", ""))
        if em is not None and timezone.is_naive(em):
            em = timezone.make_aware(em)
    except (ValueError, OverflowError):
        em = None
    # A folga nas pontas evita estourar o `datetime` nas contas com pregões.
    if em is None or not 2000 <= em.year <= 9000:
        return JsonResponse({"detail": "Data ou hora inválida."}, status=400)
    return JsonResponse(montar_replay(em))


class SMCDashboardView(PlanRequiredMixin, TemplateView):
    """Página dedicada do Painel SMC (restrita a Basic/Premium)."""

    template_name = "macro/painel_smc.html"
    required_plan = Plan.BASIC
    extra_context = {"termometros": TERMOMETROS}

    def get_context_data(self, **kwargs):
        tem_replay = self.request.user.profile.has_plan_at_least(ReplayView.required_plan)
        return super().get_context_data(tem_replay=tem_replay, **kwargs)


class ReplayView(PlanRequiredMixin, TemplateView):
    """Replay dos termômetros em um dia passado (restrito a Premium)."""

    template_name = "macro/replay.html"
    required_plan = Plan.PREMIUM

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        messages.warning(
            self.request, "O Replay do Painel SMC está disponível nos planos Premium e Premium+."
        )
        return redirect("payments:plans")

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            termometros=TERMOMETROS, limites=limites_do_replay(), **kwargs
        )


class SMCDashboardDemoView(PlanRequiredMixin, TemplateView):
    """Página demo do Painel SMC (restrita a Basic/Premium)."""

    template_name = "macro/painel_smc_demo.html"
    required_plan = Plan.BASIC


class SMCCleanView(PlanRequiredMixin, TemplateView):
    """Um termômetro só, sem topo/menu (restrita a Basic/Premium)."""

    template_name = "macro/painel_smc_clean.html"
    required_plan = Plan.BASIC

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tempo = self.kwargs.get("tempo", INTRADAY)
        if tempo not in TERMOMETROS:
            raise Http404("Termômetro desconhecido.")
        context["termometros"] = {tempo: TERMOMETROS[tempo]}
        return context
