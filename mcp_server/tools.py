"""As ferramentas que a IA do assinante (Claude ou ChatGPT) usa no SMC Lab.

Tudo é escopado pelo dono do token: a IA só vê e muda as operações do próprio assinante.
Nenhuma ferramenta apaga nem publica nada: excluir uma operação ou mandá-la para o mural
continua sendo feito por ele, no site ou no app.

Os nomes dos campos são em português de propósito: é a língua da conversa, e a IA acerta
mais o argumento quando ele tem o nome da coisa.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Profile
from api.serializers import TradeSerializer
from macro.views import painel_visivel
from trades.ai_prompts import get_analytics_rules_text
from trades.book_recommendations import get_book_recommendations_text
from trades.forms import checar_coerencia
from trades.models import ResultType, Trade
from trades.services.analytics_ia import (
    combinacoes,
    resultado_sobre_ganho_tecnico,
    trades_do_usuario,
)

from . import relatorios


class ToolError(Exception):
    """Erro que a IA consegue corrigir sozinha: volta como resultado, não como falha."""


@dataclass
class Context:
    user: Any
    base_url: str


@dataclass
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    handler: Callable[[Context, dict], dict]
    read_only: bool
    idempotent: bool

    def definition(self) -> dict:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "idempotentHint": self.read_only or self.idempotent,
                "openWorldHint": False,
            },
        }


TOOLS: dict[str, Tool] = {}


def _objeto(properties: dict, required=()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def tool(name, title, description, properties, required=(), *, read_only=False, idempotent=False):
    def decorator(fn):
        TOOLS[name] = Tool(
            name=name,
            title=title,
            description=description,
            input_schema=_objeto(properties, required),
            handler=fn,
            read_only=read_only,
            idempotent=idempotent,
        )
        return fn

    return decorator


# ---------------------------------------------------------------------------
# Campos da operação: argumento da ferramenta -> campo do modelo
# ---------------------------------------------------------------------------

CAMPOS = {
    "data_hora": "executed_at",
    "ativo": "symbol",
    "mercado": "market",
    "direcao": "direction",
    "quantidade": "quantity",
    "resultado": "result_type",
    "valor": "profit_amount",
    "moeda": "currency",
    "htf": "high_time_frame",
    "tendencia": "trend",
    "painel_smc": "smc_panel",
    "premio_desconto": "premium_discount",
    "regiao_htf": "region_htf",
    "tipo_entrada": "entry_type",
    "setup": "setup",
    "gatilho": "trigger",
    "alvo": "target_price",
    "stop": "stop_price",
    "parcial": "partial_trade",
    "ganho_tecnico": "technical_gain",
    "observacoes": "notes",
}
ARGUMENTO = {campo: argumento for argumento, campo in CAMPOS.items()}
OBRIGATORIOS = ("data_hora", "ativo", "mercado", "direcao", "quantidade", "resultado", "valor")
MAX_POR_REGISTRO = 50


def _escolha(argumento: str, descricao: str) -> dict:
    opcoes = Trade._meta.get_field(CAMPOS[argumento]).choices
    return {
        "type": "string",
        "enum": [valor for valor, _ in opcoes],
        "description": f"{descricao} " + ", ".join(f"{v} = {r}" for v, r in opcoes) + ".",
    }


OPERACAO = {
    "data_hora": {
        "type": "string",
        "description": "Data e hora da operação, AAAA-MM-DDTHH:MM, no horário de Brasília.",
    },
    "ativo": {"type": "string", "maxLength": 20, "description": "Ticker. Ex.: WINZ26, PETR4."},
    "mercado": _escolha("mercado", "Mercado."),
    "direcao": _escolha("direcao", "Direção."),
    "quantidade": {"type": "number", "exclusiveMinimum": 0, "description": "Contratos ou lotes."},
    "resultado": _escolha("resultado", "Desfecho."),
    "valor": {
        "type": "number",
        "description": "Resultado financeiro na moeda da operação. NEGATIVO quando é perda.",
    },
    "moeda": _escolha("moeda", "Moeda do valor. Sem informar, BRL."),
    "htf": _escolha("htf", "Tempo gráfico maior, em minutos."),
    "tendencia": _escolha("tendencia", "A operação em relação à tendência."),
    "painel_smc": _escolha("painel_smc", "A operação em relação ao Painel SMC."),
    "premio_desconto": _escolha("premio_desconto", "Região de prêmio ou desconto."),
    "regiao_htf": _escolha("regiao_htf", "Região no HTF."),
    "tipo_entrada": _escolha("tipo_entrada", "Tipo de entrada."),
    "setup": _escolha("setup", "Setup."),
    "gatilho": _escolha("gatilho", "Gatilho."),
    "alvo": {"type": "number", "description": "Preço do alvo."},
    "stop": {"type": "number", "description": "Preço do stop."},
    "parcial": _escolha("parcial", "Se fez parcial."),
    "ganho_tecnico": {
        "type": "number",
        "description": "Quanto a operação daria se conduzida até o alvo técnico, em dinheiro.",
    },
    "observacoes": {"type": "string", "description": "Anotações livres."},
}

DATA = {"type": "string", "format": "date"}
FILTROS = {
    "de": {**DATA, "description": "Primeiro dia, AAAA-MM-DD. Sem informar, desde o início."},
    "ate": {**DATA, "description": "Último dia, inclusive, AAAA-MM-DD. Sem informar, até hoje."},
    "ativo": {"type": "string", "description": "Parte do ticker. WIN acha WINZ26 e WING27."},
    **{
        nome: _escolha(nome, "Só operações com este valor.")
        for nome in ("mercado", "direcao", "setup", "gatilho", "resultado", "moeda")
    },
}


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------


def _data(valor, nome: str) -> date | None:
    if not valor:
        return None
    try:
        return date.fromisoformat(str(valor))
    except ValueError:
        raise ToolError(f"{nome}: use uma data válida no formato AAAA-MM-DD.") from None


def _inteiro(args: dict, nome: str, padrao: int, minimo: int, maximo: int) -> int:
    valor = args.get(nome)
    return padrao if valor is None else max(minimo, min(int(valor), maximo))


def _inicio_do_dia(dia: date) -> datetime:
    return timezone.make_aware(datetime.combine(dia, time.min))


def _filtrar(ctx: Context, args: dict):
    """As operações do dashboard (depois do último zeramento), com os filtros pedidos."""
    trades = trades_do_usuario(ctx.user).order_by("executed_at", "id")
    de, ate = _data(args.get("de"), "de"), _data(args.get("ate"), "ate")
    if de and ate and de > ate:
        raise ToolError("`de` precisa ser antes de `ate`.")
    if de:
        trades = trades.filter(executed_at__gte=_inicio_do_dia(de))
    if ate:
        trades = trades.filter(executed_at__lt=_inicio_do_dia(ate + timedelta(days=1)))
    if args.get("ativo"):
        trades = trades.filter(symbol__icontains=str(args["ativo"]).strip())
    for nome in ("mercado", "direcao", "setup", "gatilho", "resultado", "moeda"):
        if args.get(nome):
            if args[nome] not in FILTROS[nome]["enum"]:
                raise ToolError(f"{nome}: use um destes: {', '.join(FILTROS[nome]['enum'])}.")
            trades = trades.filter(**{CAMPOS[nome]: args[nome]})
    return trades


def _com_operacoes(trades) -> list[Trade]:
    lista = list(trades)
    if not lista:
        raise ToolError(
            "Nenhuma operação encontrada com esses filtros. Amplie o período ou confira com "
            "listar_operacoes."
        )
    return lista


def _operacao(ctx: Context, trade: Trade) -> dict:
    """A operação com os rótulos do site; o que não foi preenchido fica de fora."""
    dados = {"id": trade.pk}
    for argumento, campo in CAMPOS.items():
        valor = getattr(trade, campo)
        if valor in (None, ""):
            continue
        if campo == "executed_at":
            valor = timezone.localtime(valor).strftime("%Y-%m-%dT%H:%M")
        elif trade._meta.get_field(campo).choices:
            valor = str(getattr(trade, f"get_{campo}_display")())
        elif not isinstance(valor, str):
            valor = float(valor)
        dados[argumento] = valor
    faltando = [ARGUMENTO[campo] for campo in trade.missing_details()]
    if faltando:
        dados["detalhes_faltando"] = faltando
    dados["url"] = ctx.base_url + reverse("trades:trade_edit", args=[trade.pk])
    return dados


def _erros(serializer) -> str:
    return "; ".join(
        f"{ARGUMENTO.get(campo, campo)}: {' '.join(str(m) for m in mensagens)}"
        for campo, mensagens in serializer.errors.items()
    )


def _validar(
    ctx: Context, dados: dict, instance: Trade | None = None
) -> tuple[TradeSerializer, list[str]]:
    """Mesma validação do app. Devolve o serializer pronto para salvar e os avisos."""
    if not isinstance(dados, dict):
        raise ToolError("cada operação precisa ser um objeto.")
    desconhecidos = set(dados) - set(CAMPOS)
    if desconhecidos:
        raise ToolError(f"campo desconhecido: {', '.join(sorted(desconhecidos))}.")
    serializer = TradeSerializer(
        instance,
        data={CAMPOS[k]: v for k, v in dados.items() if v is not None},
        partial=instance is not None,
    )
    if not serializer.is_valid():
        raise ToolError(_erros(serializer))

    final = {
        campo: serializer.validated_data.get(campo, getattr(instance, campo, None))
        for campo in CAMPOS.values()
    }
    # No site, sinal trocado é só um aviso para quem digitou. Aqui quem erra é a IA, e uma
    # perda gravada como positiva estraga todos os relatórios sem ninguém ver.
    if instance is None or {"resultado", "valor"} & set(dados):
        if final["result_type"] == ResultType.LOSS and final["profit_amount"] > 0:
            raise ToolError("valor: é uma perda (loss), então o valor precisa ser negativo.")
        if final["result_type"] == ResultType.GAIN and final["profit_amount"] < 0:
            raise ToolError("valor: é um ganho (gain), então o valor não pode ser negativo.")

    avisos = checar_coerencia(final)
    if final["executed_at"] > timezone.now():
        avisos.append("A data está no futuro.")
    zerada_em = ctx.user.profile.last_reset_at
    if zerada_em and final["executed_at"] < zerada_em:
        avisos.append("É anterior ao último zeramento da conta: não entra nos relatórios.")
    return serializer, avisos


# ---------------------------------------------------------------------------
# Consulta
# ---------------------------------------------------------------------------


@tool(
    "ver_conta",
    "Ver a conta",
    "Plano, saldo, total de operações, período coberto e quantas estão com detalhes "
    "faltando. Bom primeiro passo para saber o que existe no diário.",
    {},
    read_only=True,
)
def ver_conta(ctx: Context, args: dict) -> dict:
    perfil = ctx.user.profile
    trades = trades_do_usuario(ctx.user).order_by("executed_at")
    primeira, ultima = trades.first(), trades.last()

    def dia(trade):
        return timezone.localtime(trade.executed_at).date().isoformat() if trade else None

    return {
        "nome": ctx.user.first_name,
        "plano": perfil.get_active_plan_display(),
        "saldo_inicial": float(perfil.initial_balance),
        "saldo_atual": float(perfil.current_balance),
        "operacoes": trades.count(),
        "primeira_operacao": dia(primeira),
        "ultima_operacao": dia(ultima),
        "operacoes_com_detalhes_faltando": trades.filter(is_complete=False).count(),
        "conta_zerada_em": (
            timezone.localtime(perfil.last_reset_at).date().isoformat()
            if perfil.last_reset_at
            else None
        ),
        "hoje": timezone.localdate().isoformat(),
    }


ORDENS = {
    "mais_recentes": ("-executed_at", "-id"),
    "mais_antigas": ("executed_at", "id"),
    "maiores_ganhos": ("-profit_amount", "-executed_at"),
    "maiores_perdas": ("profit_amount", "-executed_at"),
}


@tool(
    "listar_operacoes",
    "Listar operações",
    "Operações do diário, com filtros. Use ordenar_por para as melhores (maiores_ganhos) ou "
    "piores (maiores_perdas). Para totais, médias e padrões use relatorio_desempenho e "
    "analisar_padroes: não some a lista.",
    {
        **FILTROS,
        "so_incompletas": {
            "type": "boolean",
            "description": "Só as que têm detalhes faltando (setup, gatilho etc.).",
        },
        "ordenar_por": {"type": "string", "enum": list(ORDENS), "default": "mais_recentes"},
        "limite": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        "deslocamento": {"type": "integer", "minimum": 0, "default": 0},
    },
    read_only=True,
)
def listar_operacoes(ctx: Context, args: dict) -> dict:
    ordem = args.get("ordenar_por") or "mais_recentes"
    if ordem not in ORDENS:
        raise ToolError(f"ordenar_por: use um destes: {', '.join(ORDENS)}.")
    trades = _filtrar(ctx, args).order_by(*ORDENS[ordem])
    if args.get("so_incompletas"):
        trades = trades.filter(is_complete=False)
    limite = _inteiro(args, "limite", 20, 1, 50)
    inicio = _inteiro(args, "deslocamento", 0, 0, 10**6)
    total = trades.count()
    pagina = [_operacao(ctx, t) for t in trades[inicio : inicio + limite]]
    return {"total": total, "operacoes": pagina, "tem_mais": inicio + len(pagina) < total}


@tool(
    "relatorio_desempenho",
    "Relatório de desempenho",
    "Números prontos de um período: resultado, taxa de acerto, profit factor, payoff, "
    "drawdown, sequências, mês a mês e por característica (agrupar_por). Para comparar "
    "períodos, chame uma vez para cada um.",
    {
        **FILTROS,
        "agrupar_por": {
            "type": "array",
            "items": {"type": "string", "enum": list(relatorios.DIMENSOES)},
            "description": "Características a detalhar. Sem informar: ativo, setup e horario.",
        },
    },
    read_only=True,
)
def relatorio_desempenho(ctx: Context, args: dict) -> dict:
    agrupar_por = args.get("agrupar_por")
    if agrupar_por is None:
        agrupar_por = ["ativo", "setup", "horario"]
    if not isinstance(agrupar_por, list) or not all(
        isinstance(d, str) and d in relatorios.DIMENSOES for d in agrupar_por
    ):
        raise ToolError(f"agrupar_por: lista com {', '.join(relatorios.DIMENSOES)}.")
    trades = _com_operacoes(_filtrar(ctx, args))
    return {
        "avisos": relatorios.avisos_da_amostra(trades),
        **relatorios.relatorio(trades, agrupar_por),
    }


@tool(
    "analisar_padroes",
    "Analisar padrões",
    "Procura o que mais dá dinheiro e o que mais tira: cruza setup, gatilho, horário, dia da "
    "semana, ativo, tendência etc., uma a uma e em pares, e mostra o comportamento depois de "
    "ganhos e perdas e ao longo do dia. Traz também a orientação da casa e o que estudar.",
    {
        **FILTROS,
        "minimo_de_operacoes": {
            "type": "integer",
            "minimum": 2,
            "maximum": 100,
            "default": 5,
            "description": "Ignora padrões com menos operações que isto.",
        },
    },
    read_only=True,
)
def analisar_padroes(ctx: Context, args: dict) -> dict:
    consulta = _filtrar(ctx, args)
    trades = _com_operacoes(consulta)
    minimo = _inteiro(args, "minimo_de_operacoes", 5, 2, 100)
    analise = relatorios.padroes(trades, minimo)
    sobre_tecnico = resultado_sobre_ganho_tecnico(consulta)
    _, _, piores = combinacoes(consulta)
    saida = {
        "avisos": relatorios.avisos_da_amostra(trades),
        **analise,
        "resultado_sobre_ganho_tecnico_pct": sobre_tecnico,
        "orientacao_da_casa": get_analytics_rules_text(
            sobre_tecnico, analise["base"]["taxa_de_acerto_pct"]
        ),
    }
    livros = (settings.BOOK_SMART_MONEY_CONCEPT_URL, settings.BOOK_BLACK_BOOK_URL)
    # Sem os links configurados, o texto traria a instrução interna de configurá-los.
    if piores and all(livros):
        saida["o_que_estudar"] = get_book_recommendations_text(piores, *livros)
    return saida


@tool(
    "ver_painel_smc",
    "Ver o Painel SMC",
    "Leitura mais recente do Painel SMC (humor do mercado) e as anteriores. Pontuação acima "
    "de zero é otimista, abaixo é pessimista. Traz também a variação de EWZ e DXY.",
    {"leituras": {"type": "integer", "minimum": 1, "maximum": 40, "default": 12}},
    read_only=True,
)
def ver_painel_smc(ctx: Context, args: dict) -> dict:
    painel = painel_visivel(_inteiro(args, "leituras", 12, 1, 40))
    return {
        "leituras": [
            {
                "hora": timezone.localtime(s["measurement_time"]).strftime("%Y-%m-%dT%H:%M"),
                "pontuacao": s["total_score"],
            }
            for s in painel["scores"]
        ],
        "variacoes": {v["asset"]: v["variation_text"] for v in painel["variations"]},
    }


# ---------------------------------------------------------------------------
# Registro
# ---------------------------------------------------------------------------


@tool(
    "registrar_operacoes",
    "Registrar operações",
    f"Adiciona de 1 a {MAX_POR_REGISTRO} operações JÁ FEITAS ao diário (não envia ordem a "
    "corretora). Antes de chamar, mostre o que será gravado e espere a confirmação. Grava "
    "tudo ou nada. Operação igual a uma que já existe é ignorada, então repetir a chamada "
    "não duplica. Não invente detalhes: o que o assinante não disser, deixe de fora.",
    {
        "operacoes": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_POR_REGISTRO,
            "items": _objeto(OPERACAO, OBRIGATORIOS),
        },
        "permitir_repetidas": {
            "type": "boolean",
            "default": False,
            "description": "true só se o assinante confirmar que fez duas operações idênticas.",
        },
    },
    ["operacoes"],
    idempotent=True,
)
def registrar_operacoes(ctx: Context, args: dict) -> dict:
    operacoes = args["operacoes"]
    if not isinstance(operacoes, list) or not 1 <= len(operacoes) <= MAX_POR_REGISTRO:
        raise ToolError(f"operacoes: envie uma lista com 1 a {MAX_POR_REGISTRO} operações.")

    validas, erros = [], []
    for numero, dados in enumerate(operacoes, 1):
        try:
            validas.append((numero, *_validar(ctx, dados)))
        except ToolError as exc:
            erros.append(f"Operação {numero}: {exc}")
    if erros:
        raise ToolError("Nada foi gravado. " + " | ".join(erros))

    # Trava o perfil: a IA repete a chamada quando a resposta demora, e as duas passariam
    # juntas pela busca de repetidas.
    Profile.objects.select_for_update().get(user=ctx.user)
    ignoradas = []
    if not args.get("permitir_repetidas"):
        # Conferidas todas antes de gravar: duas iguais na mesma lista são de verdade
        # (duas entradas no mesmo minuto), não repetição de chamada.
        for item in list(validas):
            dados = item[1].validated_data
            chave = {
                campo: dados[campo]
                for campo in ("executed_at", "symbol", "direction", "quantity", "profit_amount")
            }
            if Trade.objects.filter(user=ctx.user, **chave).exists():
                validas.remove(item)
                ignoradas.append(item[0])

    registradas = []
    for _, serializer, avisos in validas:
        dados = _operacao(ctx, serializer.save(user=ctx.user))
        if avisos:
            dados["avisos"] = avisos
        registradas.append(dados)
    saida = {"registradas": registradas}
    if ignoradas:
        saida["ignoradas_por_ja_existirem"] = ignoradas
    return saida


@tool(
    "editar_operacao",
    "Editar operação",
    "Corrige uma operação ou completa os detalhes que faltam. Envie só os campos que mudam. "
    "Mostre o antes e o depois e espere a confirmação. Excluir é só pelo site ou app.",
    {
        "id": {"type": "integer", "minimum": 1, "description": "id de listar_operacoes."},
        **OPERACAO,
    },
    ["id"],
    idempotent=True,
)
def editar_operacao(ctx: Context, args: dict) -> dict:
    mudancas = {k: v for k, v in args.items() if k != "id" and v is not None}
    if not mudancas:
        raise ToolError("Diga pelo menos um campo para mudar.")
    trade = Trade.objects.select_for_update().filter(user=ctx.user, pk=int(args["id"])).first()
    if trade is None:
        raise ToolError(f"Operação {args['id']} não encontrada. Veja o id em listar_operacoes.")
    antes = _operacao(ctx, trade)
    serializer, avisos = _validar(ctx, mudancas, trade)
    depois = _operacao(ctx, serializer.save())
    return {
        "mudou": {
            campo: {"antes": antes.get(campo), "depois": depois.get(campo)}
            for campo in mudancas
            if antes.get(campo) != depois.get(campo)
        },
        "operacao": depois,
        "avisos": avisos,
    }
