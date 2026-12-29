"""O endpoint `/mcp`: Streamable HTTP do MCP, sem estado, respondendo JSON.

O transporte permite ao servidor responder um POST com `application/json` em vez de abrir
um stream SSE, e não exige sessão. É o que cabe no gunicorn síncrono do site: cada
chamada de ferramenta é uma requisição curta ao banco, sem nada para empurrar depois.
Por isso o GET (stream do servidor para o cliente) responde 405, como a especificação
prevê para quem não oferece esse canal.

A origem (`Origin`) não é conferida: a proteção que isso daria — contra DNS rebinding num
servidor local sem senha — não se aplica a um servidor público em que toda chamada exige
um bearer token emitido pelo assinante.
"""

import json
import logging
import time

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django_ratelimit.core import is_ratelimited

from . import prompts
from .acesso import planos_com_acesso, tem_acesso
from .models import ToolCall
from .oauth import base_url, bearer_token, cors, unauthorized
from .tools import TOOLS, Context, ToolError

logger = logging.getLogger(__name__)

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

INSTRUCTIONS = """\
SMC Lab é o diário de operações do assinante, um trader de Smart Money Concepts. Responda \
em português do Brasil, falando direto com ele ("você", "suas operações").

O diário registra operações JÁ FEITAS. Nada aqui envia ordens nem acessa corretora.

Para analisar:
- Use os números das ferramentas; não some listas nem estime. analisar_padroes para padrões \
e comportamento, relatorio_desempenho para períodos e comparações, listar_operacoes \
(ordenar_por) para as melhores e piores.
- Sem período definido, comece por ver_conta e diga qual período usou.
- Leia "avisos" e repasse o que importa. Poucas operações são indício, não padrão. Pares \
de características se sobrepõem: não some o resultado de um com o do outro.
- Uma boa análise traz: ponto forte, ponto fraco, uma regra prática, um próximo passo para \
a semana e, se o comportamento mostrar (piora depois de perda, operações demais no dia), \
uma orientação leve de disciplina. Inclua "orientacao_da_casa" e "o_que_estudar" quando \
vierem. Seja direto e gentil, sem promessa de ganho.

Para registrar ou editar: reúna os dados, mostre como vai ficar e grave só depois da \
confirmação. Perda tem valor negativo. Não invente setup, gatilho ou outro detalhe: \
pergunte uma vez e, se ele não souber, deixe em branco. "Hoje" e "ontem" são no horário de \
Brasília; ver_conta traz a data de hoje.

Limites: não recomende comprar ou vender ativos, não preveja o mercado e não dê diagnóstico \
psicológico. O painel e os relatórios são informativos; a decisão é dele.\
"""


def _result(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id, code: int, message: str):
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _negotiate(requested) -> str:
    return requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]


def _call_tool(token, request, params: dict) -> dict:
    nome = params.get("name")
    ferramenta = TOOLS.get(nome)
    if ferramenta is None:
        raise LookupError(nome)
    argumentos = params.get("arguments") or {}
    if not isinstance(argumentos, dict):
        return _tool_error("arguments precisa ser um objeto.")

    inicio = time.monotonic()
    ok, erro, resultado = True, "", None
    try:
        if not tem_acesso(token.user):
            raise ToolError(
                f"O conector faz parte dos planos {planos_com_acesso()}, e esta conta não tem "
                f"um deles vigente. Os planos estão em {base_url(request)}{reverse('payments:plans')}"
            )
        if is_ratelimited(
            request,
            group="mcp:ferramentas",
            key=lambda group, request: str(token.user_id),
            rate=settings.MCP_CALLS_RATE,
            increment=True,
        ):
            raise ToolError("Muitas chamadas seguidas. Espere um minuto e continue.")
        unknown = set(argumentos) - set(ferramenta.input_schema["properties"])
        if unknown:
            raise ToolError(f"Argumento(s) desconhecido(s): {', '.join(sorted(unknown))}.")
        missing = [
            r for r in ferramenta.input_schema["required"] if argumentos.get(r) in (None, "")
        ]
        if missing:
            raise ToolError(f"Faltou: {', '.join(missing)}.")
        # Savepoint: a requisição toda já é uma transação (ATOMIC_REQUESTS). Sem ele, um
        # erro no meio deixaria gravada parte do lote e impediria salvar o rastro.
        with transaction.atomic():
            resultado = ferramenta.handler(
                Context(user=token.user, base_url=base_url(request)), argumentos
            )
    except ToolError as exc:
        ok, erro = False, str(exc)
    except (TypeError, ValueError, OverflowError) as exc:
        ok, erro = False, f"Argumento inválido: {exc}"
    except Exception:  # noqa: BLE001 — a LLM recebe erro, o log recebe o traceback
        logger.exception("mcp tool %s falhou", nome)
        ok, erro = (
            False,
            "Erro interno no SMC Lab. Tente de novo; se persistir, avise o suporte.",
        )
    finally:
        if not ferramenta.read_only or not ok:
            # Leitura com sucesso não vai para o rastro: seria a maior parte das linhas e
            # não muda nada. Escrita e erro, sempre.
            ToolCall.objects.create(
                user=token.user,
                client=token.client,
                tool=nome,
                arguments=_truncate(argumentos),
                ok=ok,
                error=erro[:2000],
                duration_ms=int((time.monotonic() - inicio) * 1000),
            )

    if not ok:
        return _tool_error(erro)
    return {
        "content": [{"type": "text", "text": json.dumps(resultado, ensure_ascii=False)}],
        "isError": False,
    }


def _tool_error(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _truncate(value, limit: int = 2000):
    if isinstance(value, dict):
        return {k: _truncate(v, limit) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate(v, limit) for v in value[:100]]
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "…"
    return value


def _handle(message, token, request):
    """Uma mensagem JSON-RPC. Devolve a resposta, ou None para notificação e resposta."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Requisição JSON-RPC inválida.")
    if "method" not in message:
        return None  # resposta do cliente a algo nosso: não pedimos nada
    msg_id = message.get("id")
    if msg_id is None:
        return None  # notificação (initialized, cancelled...): nada a responder
    method = message["method"]
    params = message.get("params") or {}

    if method == "initialize":
        return _result(
            msg_id,
            {
                "protocolVersion": _negotiate(params.get("protocolVersion")),
                "capabilities": {
                    "tools": {"listChanged": False},
                    "prompts": {"listChanged": False},
                },
                "serverInfo": {
                    "name": "smclab",
                    "title": "SMC Lab",
                    "version": settings.MCP_SERVER_VERSION,
                },
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": [t.definition() for t in TOOLS.values()]})
    if method == "tools/call":
        try:
            return _result(msg_id, _call_tool(token, request, params))
        except LookupError:
            return _error(msg_id, -32602, f"Ferramenta desconhecida: {params.get('name')}")
    if method == "prompts/list":
        return _result(msg_id, {"prompts": prompts.listar()})
    if method == "prompts/get":
        try:
            return _result(msg_id, prompts.obter(params.get("name")))
        except KeyError:
            return _error(msg_id, -32602, f"Pedido desconhecido: {params.get('name')}")
    if method == "resources/list":
        return _result(msg_id, {"resources": []})
    return _error(msg_id, -32601, f"Método não suportado: {method}")


def _is_initialize(corpo) -> bool:
    return isinstance(corpo, dict) and corpo.get("method") == "initialize"


@csrf_exempt
@cors
def mcp(request):
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response

    token, motivo = bearer_token(request)
    if token is None:
        return unauthorized(request, motivo)

    try:
        corpo = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse(_error(None, -32700, "JSON inválido."), status=400)

    # No `initialize` a versão se negocia pelo corpo: o Claude abre a sessão já com o
    # cabeçalho de uma versão mais nova que as nossas, e recusar ali custava uma volta
    # a mais por conversa. Nas demais mensagens a versão já foi combinada.
    versao = request.META.get("HTTP_MCP_PROTOCOL_VERSION")
    if versao and versao not in SUPPORTED_VERSIONS and not _is_initialize(corpo):
        return JsonResponse(
            _error(None, -32600, f"MCP-Protocol-Version não suportada: {versao}"), status=400
        )

    if isinstance(corpo, list):  # lote, do transporte de 2025-03-26
        respostas = [r for r in (_handle(m, token, request) for m in corpo) if r is not None]
        if not respostas:
            return HttpResponse(status=202)
        return JsonResponse(respostas, safe=False)

    resposta = _handle(corpo, token, request)
    if resposta is None:
        return HttpResponse(status=202)
    return JsonResponse(resposta, json_dumps_params={"ensure_ascii": False})
