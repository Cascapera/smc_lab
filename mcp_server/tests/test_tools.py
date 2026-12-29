"""Ferramentas chamadas pelo /mcp, como a IA faz."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import override_settings
from django.utils import timezone

from accounts.models import Plan, Profile
from accounts.tests import create_user
from macro.models import MacroAsset, MacroScore, MacroVariation
from mcp_server.models import ToolCall
from trades.models import Trade
from trades.tests import create_trade

from .base import ConectorTestCase

NOVA = {
    "data_hora": "2026-12-28T10:15",
    "ativo": " winz26 ",
    "mercado": "indices",
    "direcao": "buy",
    "quantidade": 2,
    "resultado": "gain",
    "valor": 150.5,
}


def em(texto):
    return timezone.make_aware(datetime.fromisoformat(texto))


class FerramentasTestCase(ConectorTestCase):
    def setUp(self):
        super().setUp()
        self.conectar()

    def perda(self, valor="-50", **extra):
        return create_trade(self.user, profit_amount=Decimal(valor), result_type="loss", **extra)


class AcessoTest(FerramentasTestCase):
    def test_definicoes(self):
        ferramentas = self.rpc("tools/list").json()["result"]["tools"]
        leitura = {f["name"] for f in ferramentas if f["annotations"]["readOnlyHint"]}
        self.assertEqual(
            {f["name"] for f in ferramentas} - leitura, {"registrar_operacoes", "editar_operacao"}
        )
        for f in ferramentas:
            self.assertFalse(f["inputSchema"]["additionalProperties"])
            self.assertLessEqual(
                set(f["inputSchema"]["required"]), set(f["inputSchema"]["properties"])
            )

    def test_plano_vencido_bloqueia_a_conexao_ja_feita(self):
        create_trade(self.user)
        Profile.objects.update(plan_expires_at=timezone.now() - timedelta(days=1))
        self.assertIn("faz parte dos planos", self.chamar("listar_operacoes"))
        self.assertIn("faz parte dos planos", self.chamar("registrar_operacoes", operacoes=[NOVA]))
        self.assertEqual(Trade.objects.count(), 1)

    def test_so_ve_e_muda_as_proprias(self):
        alheia = create_trade(create_user(email="outro@test.com"), symbol="SEGREDO")
        create_trade(self.user)
        self.assertEqual(self.chamar("listar_operacoes")["total"], 1)
        self.assertEqual(self.chamar("ver_conta")["operacoes"], 1)
        self.assertIn("não encontrada", self.chamar("editar_operacao", id=alheia.pk, ativo="X"))
        alheia.refresh_from_db()
        self.assertEqual(alheia.symbol, "SEGREDO")

    @override_settings(RATELIMIT_ENABLE=True, MCP_CALLS_RATE="2/m")
    def test_limite_de_chamadas(self):
        respostas = [self.chamar("ver_conta") for _ in range(3)]
        self.assertIn("Muitas chamadas", respostas[2])

    def test_argumentos_ruins_nao_viram_500(self):
        for ferramenta, argumentos in (
            ("ver_conta", {"x": 1}),
            ("listar_operacoes", {"de": "2026-02-30"}),
            ("listar_operacoes", {"de": 5}),
            ("listar_operacoes", {"de": "2026-12-02", "ate": "2026-12-01"}),
            ("listar_operacoes", {"limite": "abc"}),
            ("listar_operacoes", {"setup": "nada"}),
            ("listar_operacoes", {"setup": ["flip"]}),
            ("relatorio_desempenho", {"agrupar_por": [["ativo"]]}),
            ("registrar_operacoes", {}),
            ("registrar_operacoes", {"operacoes": ["x"]}),
            ("registrar_operacoes", {"operacoes": [NOVA] * 51}),
            ("editar_operacao", {"id": 1}),
            ("editar_operacao", {"id": 10**30, "ativo": "X"}),
        ):
            with self.subTest(ferramenta=ferramenta, argumentos=str(argumentos)[:60]):
                resposta = self.chamar(ferramenta, **argumentos)
                self.assertIsInstance(resposta, str)
                self.assertNotIn("Erro interno", resposta)

    def test_erro_interno_nao_vaza_detalhe_e_fica_no_rastro(self):
        with patch("mcp_server.tools.painel_visivel", side_effect=RuntimeError("senha=1")):
            with self.assertLogs("mcp_server.views", "ERROR"):
                self.assertNotIn("senha", self.chamar("ver_painel_smc"))
        self.assertFalse(ToolCall.objects.get().ok)


class RegistroTest(FerramentasTestCase):
    def test_registra_privada_no_horario_de_brasilia(self):
        saida = self.chamar("registrar_operacoes", operacoes=[NOVA])
        trade = Trade.objects.get()
        self.assertEqual(trade.symbol, "WINZ26")
        self.assertEqual(trade.executed_at, em("2026-12-28T10:15"))
        self.assertEqual((trade.is_public, trade.display_as_anonymous), (False, True))
        # O que não foi dito fica em branco, inclusive o painel, que tem padrão no modelo.
        self.assertEqual((trade.smc_panel, trade.is_complete), ("", False))
        self.assertIn("setup", saida["registradas"][0]["detalhes_faltando"])
        self.user.profile.refresh_from_db()
        self.assertEqual(self.user.profile.current_balance, Decimal("150.50"))

    def test_repetir_a_chamada_nao_duplica(self):
        lote = [NOVA, NOVA, {**NOVA, "ativo": "WDOF27"}]
        self.assertEqual(len(self.chamar("registrar_operacoes", operacoes=lote)["registradas"]), 3)
        saida = self.chamar("registrar_operacoes", operacoes=lote)
        self.assertEqual(saida["ignoradas_por_ja_existirem"], [1, 2, 3])
        self.assertEqual(Trade.objects.count(), 3)
        self.chamar("registrar_operacoes", operacoes=[NOVA], permitir_repetidas=True)
        self.assertEqual(Trade.objects.count(), 4)

    def test_lote_com_erro_nao_grava_nada(self):
        erro = self.chamar(
            "registrar_operacoes",
            operacoes=[
                NOVA,
                {**NOVA, "resultado": "loss"},
                {**NOVA, "mercado": "marte"},
                {**NOVA, "is_public": True},
            ],
        )
        self.assertIn("Operação 2: valor", erro)
        self.assertIn("Operação 3: mercado", erro)
        self.assertIn("Operação 4: campo desconhecido", erro)
        self.assertFalse(Trade.objects.exists())

    def test_falha_no_meio_da_gravacao_desfaz_o_lote(self):
        original, chamadas = Trade.save, []

        def falha_na_segunda(trade, *args, **kwargs):
            chamadas.append(1)
            if len(chamadas) == 2:
                raise RuntimeError("banco")
            return original(trade, *args, **kwargs)

        with patch.object(Trade, "save", falha_na_segunda):
            with self.assertLogs("mcp_server.views", "ERROR"):
                self.chamar("registrar_operacoes", operacoes=[NOVA, {**NOVA, "ativo": "PETR4"}])
        self.assertEqual((Trade.objects.count(), ToolCall.objects.count()), (0, 1))

    def test_avisa_o_que_nao_entra_no_relatorio(self):
        Profile.objects.update(last_reset_at=em("2026-12-29T00:00"))
        saida = self.chamar("registrar_operacoes", operacoes=[NOVA])
        self.assertIn("zeramento", saida["registradas"][0]["avisos"][0])
        self.assertEqual(self.chamar("listar_operacoes")["total"], 0)

    def test_editar_muda_so_o_pedido(self):
        trade = create_trade(self.user, notes="minha nota", is_public=True)
        saida = self.chamar("editar_operacao", id=trade.pk, setup="fvg", quantidade=100)
        self.assertEqual(saida["mudou"], {"setup": {"antes": "Flip", "depois": "FVG"}})
        trade.refresh_from_db()
        self.assertEqual((trade.setup, trade.notes, trade.is_public), ("fvg", "minha nota", True))
        self.assertIn("negativo", self.chamar("editar_operacao", id=trade.pk, resultado="loss"))

    def test_rastro_guarda_escrita_e_nao_leitura(self):
        self.chamar("ver_conta")
        self.assertFalse(ToolCall.objects.exists())
        self.chamar("registrar_operacoes", operacoes=[NOVA])
        self.assertEqual(ToolCall.objects.get().tool, "registrar_operacoes")


class ConsultaTest(FerramentasTestCase):
    def test_filtro_por_dia_usa_o_horario_de_brasilia(self):
        create_trade(self.user, symbol="TARDE", executed_at=em("2026-12-10T23:30"))
        create_trade(self.user, symbol="DEPOIS", executed_at=em("2026-12-11T00:10"))
        saida = self.chamar("listar_operacoes", de="2026-12-10", ate="2026-12-10")
        self.assertEqual([o["ativo"] for o in saida["operacoes"]], ["TARDE"])

    def test_melhores_e_piores_com_paginacao(self):
        for valor in ("10", "300", "20"):
            create_trade(self.user, profit_amount=Decimal(valor))
        self.perda("-80")
        saida = self.chamar("listar_operacoes", ordenar_por="maiores_ganhos", limite=1)
        self.assertEqual((saida["operacoes"][0]["valor"], saida["tem_mais"]), (300.0, True))
        saida = self.chamar("listar_operacoes", ordenar_por="maiores_perdas", limite=1)
        self.assertEqual(saida["operacoes"][0]["valor"], -80.0)

    def test_relatorio(self):
        create_trade(self.user, profit_amount=Decimal("100"), executed_at=em("2026-11-03T10:00"))
        self.perda("-40", executed_at=em("2026-11-04T11:00"))
        self.perda("-10", executed_at=em("2026-12-01T11:00"))
        create_trade(
            self.user,
            profit_amount=Decimal("20"),
            currency="USD",
            executed_at=em("2026-12-02T10:00"),
        )
        saida = self.chamar("relatorio_desempenho", agrupar_por=["horario"])
        resumo = saida["resumo"]
        self.assertEqual(
            [resumo[c] for c in ("operacoes", "taxa_de_acerto_pct", "resultado", "profit_factor")],
            [4, 50.0, 70.0, 2.4],
        )
        self.assertEqual(resumo["drawdown_maximo"], -50.0)
        self.assertEqual((resumo["maior_sequencia_de_perdas"], resumo["dias_positivos"]), (2, 2))
        self.assertEqual(
            {m: v["resultado"] for m, v in saida["por_mes"].items()},
            {"2026-11": 60.0, "2026-12": 10.0},
        )
        self.assertEqual(saida["por_moeda"], {"BRL": 50.0, "USD": 20.0})
        self.assertEqual(saida["por_horario"][0]["grupo"], "10h-11h")
        self.assertTrue(any("sem conversão" in a for a in saida["avisos"]))
        self.assertIn("Nenhuma operação", self.chamar("relatorio_desempenho", ativo="XPTO"))

    def test_bate_com_o_dashboard_do_site(self):
        from trades.services.analytics_ia import montar_contexto

        for i, valor in enumerate(("100", "-30", "-45.5", "80", "0", "-12")):
            tipo = "gain" if float(valor) > 0 else "loss" if float(valor) < 0 else "break_even"
            create_trade(
                self.user,
                profit_amount=Decimal(valor),
                result_type=tipo,
                executed_at=em(f"2026-12-0{i // 2 + 1}T1{i}:00"),
            )
        site = montar_contexto(self.user)["advanced"]
        ia = self.chamar("relatorio_desempenho")["resumo"]
        for no_site, na_ia in (
            ("profit_factor", "profit_factor"),
            ("payoff", "payoff"),
            ("max_drawdown", "drawdown_maximo"),
            ("longest_loss_streak", "maior_sequencia_de_perdas"),
            ("total_profit", "resultado"),
            ("best_trade", "melhor_operacao"),
            ("avg_loss", "media_das_perdas"),
        ):
            self.assertAlmostEqual(site[no_site], ia[na_ia], places=2, msg=no_site)

    @override_settings(BOOK_SMART_MONEY_CONCEPT_URL="", BOOK_BLACK_BOOK_URL="")
    def test_padroes(self):
        for dia in range(1, 7):
            create_trade(
                self.user, setup="fvg", trigger="gift", executed_at=em(f"2026-12-0{dia}T10:00")
            )
            self.perda(setup="choch", trigger="bota", executed_at=em(f"2026-12-0{dia}T15:00"))
        saida = self.chamar("analisar_padroes")
        positivos = [p["quando"] for p in saida["padroes_positivos"]]
        negativos = [p["quando"] for p in saida["padroes_negativos"]]
        self.assertIn({"horario": "10h-11h"}, positivos)
        self.assertIn({"horario": "15h-16h"}, negativos)
        # "FVG", "Gift" e "FVG + Gift" são as mesmas operações: uma linha só.
        self.assertEqual(len(positivos), 1)
        depois = saida["comportamento"]["logo_depois_de_um_ganho_no_mesmo_dia"]
        self.assertEqual((depois["operacoes"], depois["resultado"]), (6, -300.0))
        self.assertTrue(any("amostra pequena" in a for a in saida["avisos"]))
        self.assertNotIn("configure BOOK", json.dumps(saida))
        with override_settings(BOOK_SMART_MONEY_CONCEPT_URL="u1", BOOK_BLACK_BOOK_URL="u2"):
            self.assertIn("p. 84", self.chamar("analisar_padroes")["o_que_estudar"])

    def test_painel_so_mostra_ewz_e_dxy(self):
        agora = timezone.now()
        MacroScore.objects.create(measurement_time=agora, total_score=7, variation_sum=1.2)
        for nome in ("iShares MSCI Brazil (EWZ)", "Ativo Secreto"):
            ativo = MacroAsset.objects.create(name=nome, value_base=1)
            MacroVariation.objects.create(
                asset=ativo, measurement_time=agora, variation_text="1%", variation_decimal=0.01
            )
        saida = self.chamar("ver_painel_smc")
        self.assertEqual(saida["variacoes"], {"EWZ": "1%"})
        self.assertEqual(saida["leituras"][0]["pontuacao"], 7)
        self.assertNotIn("Secreto", json.dumps(saida))

    def test_conta_vazia_e_plano(self):
        Profile.objects.update(plan=Plan.PREMIUM)
        saida = self.chamar("ver_conta")
        self.assertEqual((saida["operacoes"], saida["primeira_operacao"]), (0, None))
        self.assertEqual(saida["plano"], "Premium")
        self.assertNotIn(self.user.email, json.dumps(saida))
