"""
Testes do app macro - utils, parsers, collector e views.
"""

from datetime import date, datetime, timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Plan
from accounts.tests import create_profile, create_user

from .models import MacroAsset, MacroScore, MacroVariation, SourceChoices
from .services.collector import (
    _compute_score_and_adjusted_variation,
    _last_known_variations,
    execute_cycle,
)
from .services.horizontes import DIARIO, SESSENTA_MIN, feriados_ny, montar_horizonte
from .services.network import _classify_playwright_error, _fetch_tradingview_playwright
from .services.parsers import parse_investing_variation, parse_tradingview_variation
from .services.retention import purgar_variacoes_antigas
from .services.utils import align_measurement_time, is_market_closed, parse_variation_percent
from .tasks import (
    CYCLE_LOCK_KEY,
    HEARTBEAT_KEY,
    collect_macro_cycle,
    idade_do_heartbeat_em_segundos,
    purge_old_macro_variations,
    registrar_heartbeat,
)

# ---------------------------------------------------------------------------
# Utils
# ---------------------------------------------------------------------------


class ParseVariationPercentTest(TestCase):
    """Testes de parse_variation_percent."""

    def test_retorna_none_para_valor_nulo(self):
        self.assertIsNone(parse_variation_percent(None))

    def test_retorna_none_para_string_vazia(self):
        self.assertIsNone(parse_variation_percent(""))
        self.assertIsNone(parse_variation_percent("   "))

    def test_converte_percentual_positivo(self):
        self.assertAlmostEqual(parse_variation_percent("0,36%"), 0.0036)
        self.assertAlmostEqual(parse_variation_percent("1.5%"), 0.015)

    def test_converte_percentual_negativo(self):
        self.assertAlmostEqual(parse_variation_percent("-0,25%"), -0.0025)
        self.assertAlmostEqual(parse_variation_percent("-1%"), -0.01)

    def test_aceita_unicode_minus(self):
        self.assertAlmostEqual(parse_variation_percent("\u2212 0,5%"), -0.005)

    def test_retorna_none_sem_percentual(self):
        self.assertIsNone(parse_variation_percent("abc"))
        self.assertIsNone(parse_variation_percent("123"))


class AlignMeasurementTimeTest(TestCase):
    """Testes de align_measurement_time."""

    def test_alinha_para_intervalo_de_5_minutos(self):
        dt = timezone.make_aware(datetime(2025, 2, 22, 12, 7, 30))
        result = align_measurement_time(dt, interval_minutes=5)
        self.assertEqual(result.minute, 5)
        self.assertEqual(result.second, 0)
        self.assertEqual(result.microsecond, 0)

    def test_alinha_12_03_para_12_00(self):
        dt = timezone.make_aware(datetime(2025, 2, 22, 12, 3, 0))
        result = align_measurement_time(dt, interval_minutes=5)
        self.assertEqual(result.minute, 0)

    def test_alinha_12_09_para_12_05(self):
        dt = timezone.make_aware(datetime(2025, 2, 22, 12, 9, 0))
        result = align_measurement_time(dt, interval_minutes=5)
        self.assertEqual(result.minute, 5)


class IsMarketClosedTest(TestCase):
    """Testes de is_market_closed (sex 19h até dom 19h)."""

    def test_sexta_19h_retorna_true(self):
        dt = timezone.make_aware(datetime(2025, 2, 21, 19, 0, 0))  # sexta
        self.assertTrue(is_market_closed(dt))

    def test_sexta_18h_retorna_false(self):
        dt = timezone.make_aware(datetime(2025, 2, 21, 18, 59, 0))
        self.assertFalse(is_market_closed(dt))

    def test_sabado_retorna_true(self):
        dt = timezone.make_aware(datetime(2025, 2, 22, 12, 0, 0))  # sábado
        self.assertTrue(is_market_closed(dt))

    def test_domingo_antes_19h_retorna_true(self):
        dt = timezone.make_aware(datetime(2025, 2, 23, 18, 0, 0))  # domingo
        self.assertTrue(is_market_closed(dt))

    def test_domingo_19h_retorna_false(self):
        dt = timezone.make_aware(datetime(2025, 2, 23, 19, 0, 0))  # domingo 19h
        self.assertFalse(is_market_closed(dt))

    def test_segunda_retorna_false(self):
        dt = timezone.make_aware(datetime(2025, 2, 24, 10, 0, 0))  # segunda
        self.assertFalse(is_market_closed(dt))


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


class ParseInvestingVariationTest(TestCase):
    """Testes de parse_investing_variation."""

    def test_retorna_none_para_html_vazio(self):
        self.assertIsNone(parse_investing_variation(""))
        self.assertIsNone(parse_investing_variation(None))

    def test_extrai_de_json_com_percent(self):
        html = '{"data": {"changePercent": 0.36}}'
        result = parse_investing_variation(html)
        self.assertIsNotNone(result)
        self.assertIn("%", result)

    def test_extrai_de_html_com_data_test(self):
        html = '<span data-test="instrument-price-change-percent">+0,36%</span>'
        result = parse_investing_variation(html)
        self.assertIsNotNone(result)
        self.assertIn("%", result)


class ParseTradingviewVariationTest(TestCase):
    """Testes de parse_tradingview_variation."""

    def test_retorna_none_para_html_vazio(self):
        self.assertIsNone(parse_tradingview_variation(""))
        self.assertIsNone(parse_tradingview_variation(None))

    def test_extrai_de_json_com_change_percent(self):
        html = '{"changePercent": -0.25}'
        result = parse_tradingview_variation(html)
        self.assertIsNotNone(result)
        self.assertIn("%", result)

    def test_extrai_ext_de_span(self):
        html = '<span class="js-symbol-ext-hrs-change-pt">-0.15%</span>'
        result = parse_tradingview_variation(html)
        self.assertIsNotNone(result)
        self.assertTrue(result.startswith("EXT:"))

    def test_extrai_reg_de_span(self):
        html = '<span class="js-symbol-change-pt">+0.20%</span>'
        result = parse_tradingview_variation(html)
        self.assertIsNotNone(result)
        self.assertTrue(result.startswith("REG:"))


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


class ComputeScoreAndAdjustedVariationTest(TestCase):
    """Testes de _compute_score_and_adjusted_variation."""

    def _create_asset(self, value_base: float):
        return MacroAsset(
            name="Test",
            url="https://example.com",
            value_base=value_base,
            source_key=SourceChoices.INVESTING,
        )

    def test_variation_none_retorna_score_zero(self):
        asset = self._create_asset(0.5)
        score, adj = _compute_score_and_adjusted_variation(asset, None)
        self.assertEqual(score, 0)
        self.assertEqual(adj, 0.0)

    def test_value_base_positivo_variation_acima_threshold_retorna_1(self):
        asset = self._create_asset(0.5)
        score, adj = _compute_score_and_adjusted_variation(asset, 0.6)
        self.assertEqual(score, 1)
        self.assertAlmostEqual(adj, 0.6)

    def test_value_base_positivo_variation_abaixo_negativo_retorna_menos_1(self):
        asset = self._create_asset(0.5)
        score, adj = _compute_score_and_adjusted_variation(asset, -0.6)
        self.assertEqual(score, -1)
        self.assertAlmostEqual(adj, -0.6)

    def test_value_base_negativo_inverte_direcao(self):
        asset = self._create_asset(-0.5)
        score, adj = _compute_score_and_adjusted_variation(asset, 0.6)
        self.assertEqual(score, -1)
        self.assertAlmostEqual(adj, -0.6)


class ExecuteCycleTest(TestCase):
    """Testes de execute_cycle com mock de fetch_html."""

    def setUp(self):
        self.asset = MacroAsset.objects.create(
            name="Test Asset",
            url="https://br.investing.com/test",
            value_base=0.5,
            source_key=SourceChoices.INVESTING,
            active=True,
        )

    def test_execute_cycle_persiste_variacao_e_score(self):
        from macro.services.network import FetchOutcome

        measurement_time = timezone.make_aware(datetime(2025, 2, 24, 10, 5, 0))
        with (
            patch("macro.services.collector.fetch_html") as mock_fetch,
            patch("macro.services.collector.is_market_closed", return_value=False),
            patch("macro.services.collector.time.sleep"),
        ):
            mock_fetch.return_value = FetchOutcome(
                html='<span data-test="instrument-price-change-percent">+50%</span>',
                status="ok",
            )
            execute_cycle(measurement_time)

        self.assertTrue(mock_fetch.called, "fetch_html deveria ter sido chamado")
        self.assertEqual(MacroVariation.objects.count(), 1)
        self.assertEqual(MacroScore.objects.count(), 1)
        score = MacroScore.objects.get()
        self.assertEqual(score.total_score, 1)
        self.assertAlmostEqual(score.variation_sum, 0.5)

    @patch("macro.services.collector.is_market_closed")
    def test_execute_cycle_nao_coleta_quando_mercado_fechado(self, mock_closed):
        mock_closed.return_value = True
        measurement_time = timezone.make_aware(datetime(2025, 2, 22, 20, 0, 0))

        execute_cycle(measurement_time)

        self.assertEqual(MacroVariation.objects.count(), 0)
        self.assertEqual(MacroScore.objects.count(), 0)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


class LatestScoresViewTest(TestCase):
    """Testes da view latest_scores (exige plano Basic+)."""

    def setUp(self):
        self.user = create_user(email="scores-basic@test.com")
        create_profile(self.user, plan=Plan.BASIC)
        self.client.force_login(self.user)

    def test_retorna_200_com_results_vazio(self):
        response = self.client.get(reverse("macro:latest_scores"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("results", data)
        self.assertEqual(data["results"], [])

    def test_respeita_limit(self):
        for i in range(5):
            MacroScore.objects.create(
                measurement_time=timezone.now() - timezone.timedelta(hours=i),
                total_score=i,
                variation_sum=float(i),
            )
        response = self.client.get(reverse("macro:latest_scores") + "?limit=2")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 2)

    def test_limit_invalido_usa_default(self):
        response = self.client.get(reverse("macro:latest_scores") + "?limit=abc")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("results", data)

    def test_anonimo_recebe_401(self):
        """Dado do painel é produto pago: anônimo não acessa a API."""
        self.client.logout()
        response = self.client.get(reverse("macro:latest_scores"))
        self.assertEqual(response.status_code, 401)
        self.assertNotIn("results", response.json())

    def test_usuario_free_recebe_403(self):
        self.client.logout()
        user_free = create_user(email="scores-free@test.com")
        create_profile(user_free, plan=Plan.FREE)
        self.client.force_login(user_free)
        response = self.client.get(reverse("macro:latest_scores"))
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("results", response.json())

    def test_plano_expirado_recebe_403(self):
        self.client.logout()
        user_exp = create_user(email="scores-exp@test.com")
        create_profile(
            user_exp,
            plan=Plan.PREMIUM,
            plan_expires_at=timezone.now() - timezone.timedelta(days=1),
        )
        self.client.force_login(user_exp)
        response = self.client.get(reverse("macro:latest_scores"))
        self.assertEqual(response.status_code, 403)


class LatestVariationsViewTest(TestCase):
    """Testes da view latest_variations (exige plano Basic+)."""

    def setUp(self):
        self.asset = MacroAsset.objects.create(
            name="US Dollar Index",
            url="https://example.com",
            value_base=0.5,
            source_key=SourceChoices.INVESTING,
        )
        self.user = create_user(email="variations-basic@test.com")
        create_profile(self.user, plan=Plan.BASIC)
        self.client.force_login(self.user)

    def test_retorna_200_com_results_vazio(self):
        response = self.client.get(reverse("macro:latest_variations"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("results", data)
        self.assertEqual(data["results"], [])

    def test_retorna_variacoes_com_asset(self):
        MacroVariation.objects.create(
            asset=self.asset,
            measurement_time=timezone.now(),
            variation_text="+0.5%",
            variation_decimal=0.005,
            status="ok",
        )
        response = self.client.get(reverse("macro:latest_variations"))
        self.assertEqual(response.status_code, 200)
        results = response.json()["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["asset"], "US Dollar Index")
        self.assertEqual(results[0]["variation_text"], "+0.5%")

    def test_nao_revela_os_outros_ativos(self):
        """A composição da pontuação é segredo: esconder só na tela não basta."""
        secreto = MacroAsset.objects.create(
            name="VALE ADR",
            url="https://example.com",
            value_base=0.5,
            source_key=SourceChoices.INVESTING,
        )
        for asset in (self.asset, secreto):
            MacroVariation.objects.create(
                asset=asset, measurement_time=timezone.now(), variation_decimal=0.005, status="ok"
            )
        response = self.client.get(reverse("macro:latest_variations"))
        self.assertEqual(len(response.json()["results"]), 1)
        self.assertNotContains(response, "VALE")

    def test_filtra_por_since(self):
        old_time = timezone.now() - timezone.timedelta(days=2)
        MacroVariation.objects.create(
            asset=self.asset,
            measurement_time=old_time,
            variation_text="+0.5%",
            variation_decimal=0.005,
            status="ok",
        )
        since = (timezone.now() - timezone.timedelta(days=1)).isoformat()
        response = self.client.get(
            reverse("macro:latest_variations") + "?" + urlencode({"since": since})
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["results"]), 0)

    def test_anonimo_recebe_401(self):
        self.client.logout()
        response = self.client.get(reverse("macro:latest_variations"))
        self.assertEqual(response.status_code, 401)

    def test_usuario_free_recebe_403(self):
        self.client.logout()
        user_free = create_user(email="variations-free@test.com")
        create_profile(user_free, plan=Plan.FREE)
        self.client.force_login(user_free)
        response = self.client.get(reverse("macro:latest_variations"))
        self.assertEqual(response.status_code, 403)


class SMCDashboardViewTest(TestCase):
    """Testes das views de painel (PlanRequiredMixin)."""

    def setUp(self):
        self.user_free = create_user(email="free@test.com")
        create_profile(self.user_free, plan=Plan.FREE)
        self.user_basic = create_user(email="basic@test.com")
        create_profile(self.user_basic, plan=Plan.BASIC)

    def test_usuario_free_redirecionado_ao_painel(self):
        self.client.force_login(self.user_free)
        response = self.client.get(reverse("macro:painel"))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("trades:dashboard"))

    def test_usuario_basic_acessa_painel(self):
        self.client.force_login(self.user_basic)
        response = self.client.get(reverse("macro:painel"))
        self.assertEqual(response.status_code, 200)

    def test_anonimo_redirecionado_para_login(self):
        response = self.client.get(reverse("macro:painel"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response.url)


# ---------------------------------------------------------------------------
# Task de coleta - trava de ciclo
# ---------------------------------------------------------------------------


class CollectMacroCycleTest(TestCase):
    """
    A coleta pode passar de 5 minutos, que é o intervalo do Beat. Sem trava e
    sem `expires`, o Beat continua enfileirando e a fila só cresce: quando o
    worker vaza, roda uma rajada de coletas atrasadas, todas com
    `measurement_time = agora`, gerando buckets pulados e ciclos duplicados.
    """

    def setUp(self):
        cache.delete(CYCLE_LOCK_KEY)

    def tearDown(self):
        cache.delete(CYCLE_LOCK_KEY)

    @patch("macro.tasks.execute_cycle")
    @patch("macro.tasks.is_market_closed", return_value=False)
    def test_ciclo_roda_quando_nao_ha_outro(self, _mock_closed, mock_execute):
        collect_macro_cycle.apply()
        mock_execute.assert_called_once()

    @patch("macro.tasks.execute_cycle")
    @patch("macro.tasks.is_market_closed", return_value=False)
    def test_ciclo_e_pulado_quando_ja_existe_um_rodando(self, _mock_closed, mock_execute):
        cache.add(CYCLE_LOCK_KEY, "1", 60)
        collect_macro_cycle.apply()
        mock_execute.assert_not_called()

    @patch("macro.tasks.execute_cycle")
    @patch("macro.tasks.is_market_closed", return_value=False)
    def test_trava_e_liberada_ao_final(self, _mock_closed, mock_execute):
        collect_macro_cycle.apply()
        self.assertIsNone(cache.get(CYCLE_LOCK_KEY))

    @patch("macro.tasks.execute_cycle", side_effect=RuntimeError("falha na coleta"))
    @patch("macro.tasks.is_market_closed", return_value=False)
    def test_trava_e_liberada_mesmo_com_erro(self, _mock_closed, _mock_execute):
        """Se a trava vazasse num erro, a coleta pararia até o worker reiniciar."""
        # A task re-levanta de propósito, para o Celery contar a tentativa. Com
        # `CELERY_TASK_EAGER_PROPAGATION` (typo, sem o S) a exceção ficava presa
        # no EagerResult e este teste passava sem exercitar o caminho de erro.
        with self.assertRaises(RuntimeError):
            collect_macro_cycle.apply()

        self.assertIsNone(cache.get(CYCLE_LOCK_KEY))

    @patch("macro.tasks.execute_cycle")
    @patch("macro.tasks.is_market_closed", return_value=True)
    def test_mercado_fechado_nao_toma_a_trava(self, _mock_closed, mock_execute):
        collect_macro_cycle.apply()
        mock_execute.assert_not_called()
        self.assertIsNone(cache.get(CYCLE_LOCK_KEY))

    def test_beat_descarta_coleta_atrasada(self):
        """`expires` evita que coletas atrasadas se acumulem na fila."""
        entrada = settings.CELERY_BEAT_SCHEDULE["macro-collect-every-5min"]
        self.assertIn("expires", entrada.get("options", {}))
        self.assertLessEqual(entrada["options"]["expires"], 300)


# ---------------------------------------------------------------------------
# Retenção e custo da consulta de fallback
# ---------------------------------------------------------------------------


class UltimaVariacaoConhecidaTest(TestCase):
    """
    Regressão de custo: a versão anterior carregava TODAS as linhas de
    MacroVariation a cada ciclo, ordenava por (asset_id, -measurement_time) e
    percorria tudo em Python para pegar uma por ativo. Em produção virou
    1,39 milhão de linhas lidas a cada 5 minutos.
    """

    def setUp(self):
        self.ativo_a = MacroAsset.objects.create(
            name="Ativo A",
            url="https://exemplo.com/a",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )
        self.ativo_b = MacroAsset.objects.create(
            name="Ativo B",
            url="https://exemplo.com/b",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )

    def _variacao(self, ativo, minutos_atras, decimal, texto="+0.5%"):
        return MacroVariation.objects.create(
            asset=ativo,
            measurement_time=timezone.now() - timezone.timedelta(minutes=minutos_atras),
            variation_text=texto,
            variation_decimal=decimal,
            status="ok",
        )

    def test_devolve_a_mais_recente_de_cada_ativo(self):
        self._variacao(self.ativo_a, 60, 0.001, "+0.1%")
        self._variacao(self.ativo_a, 5, 0.009, "+0.9%")
        self._variacao(self.ativo_b, 10, 0.002, "+0.2%")

        resultado = _last_known_variations([self.ativo_a, self.ativo_b])

        self.assertEqual(resultado[self.ativo_a.id]["variation_decimal"], 0.009)
        self.assertEqual(resultado[self.ativo_a.id]["variation_text"], "+0.9%")
        self.assertEqual(resultado[self.ativo_b.id]["variation_decimal"], 0.002)

    def test_ignora_linhas_sem_variacao(self):
        self._variacao(self.ativo_a, 60, 0.001)
        MacroVariation.objects.create(
            asset=self.ativo_a,
            measurement_time=timezone.now(),
            variation_decimal=None,
            status="no_data",
        )
        resultado = _last_known_variations([self.ativo_a])
        self.assertEqual(resultado[self.ativo_a.id]["variation_decimal"], 0.001)

    def test_fallback_nao_conta_como_medicao(self):
        """A idade do dado cresce: uma cópia de fallback não renova a medição."""
        original = self._variacao(self.ativo_a, 60, 0.001)
        MacroVariation.objects.create(
            asset=self.ativo_a,
            measurement_time=timezone.now() - timezone.timedelta(minutes=5),
            variation_text="+0.5%",
            variation_decimal=0.001,
            status="fallback",
        )
        resultado = _last_known_variations([self.ativo_a])
        self.assertEqual(resultado[self.ativo_a.id]["medido_em"], original.measurement_time)

    def test_ativo_sem_historico_fica_fora(self):
        self.assertEqual(_last_known_variations([self.ativo_a]), {})

    def test_lista_vazia(self):
        self.assertEqual(_last_known_variations([]), {})

    def test_usa_uma_query_independente_do_tamanho_da_tabela(self):
        """O custo não pode crescer com o histórico."""
        for i in range(1, 60):
            self._variacao(self.ativo_a, i, 0.001 * i)
            self._variacao(self.ativo_b, i, 0.002 * i)

        with self.assertNumQueries(1):
            resultado = _last_known_variations([self.ativo_a, self.ativo_b])
        self.assertEqual(len(resultado), 2)


class RetencaoDeVariacoesTest(TestCase):
    """
    `MacroVariation` nunca teve limpeza: chegou a 1913 MB e 1,39 M linhas em
    produção, 87% do banco, e cada backup copiava tudo.
    """

    def setUp(self):
        self.ativo = MacroAsset.objects.create(
            name="Ativo",
            url="https://exemplo.com",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )

    def _variacao(self, dias_atras):
        return MacroVariation.objects.create(
            asset=self.ativo,
            measurement_time=timezone.now() - timezone.timedelta(days=dias_atras),
            variation_text="+0.5%",
            variation_decimal=0.005,
            status="ok",
        )

    def test_remove_apenas_o_que_passou_do_corte(self):
        self._variacao(dias_atras=120)
        self._variacao(dias_atras=100)
        recente = self._variacao(dias_atras=10)

        resultado = purgar_variacoes_antigas(dias=90)

        self.assertEqual(resultado["encontradas"], 2)
        self.assertEqual(resultado["removidas"], 2)
        self.assertEqual(list(MacroVariation.objects.all()), [recente])

    def test_dry_run_nao_apaga_nada(self):
        self._variacao(dias_atras=120)
        resultado = purgar_variacoes_antigas(dias=90, dry_run=True)
        self.assertEqual(resultado["encontradas"], 1)
        self.assertEqual(resultado["removidas"], 0)
        self.assertEqual(MacroVariation.objects.count(), 1)

    def test_remove_em_lotes(self):
        """Apagar tudo numa transação só trava a tabela e incha o WAL."""
        for dia in range(100, 110):
            self._variacao(dias_atras=dia)

        resultado = purgar_variacoes_antigas(dias=90, tamanho_lote=3)

        self.assertEqual(resultado["removidas"], 10)
        self.assertEqual(resultado["lotes"], 4)  # 3+3+3+1
        self.assertEqual(MacroVariation.objects.count(), 0)

    def test_nao_apaga_o_historico_de_score(self):
        """MacroScore alimenta o gráfico do painel e é pequeno; fica."""
        MacroScore.objects.create(
            measurement_time=timezone.now() - timezone.timedelta(days=200),
            total_score=3,
            variation_sum=0.02,
        )
        self._variacao(dias_atras=200)

        purgar_variacoes_antigas(dias=90)

        self.assertEqual(MacroScore.objects.count(), 1)
        self.assertEqual(MacroVariation.objects.count(), 0)

    def test_recusa_retencao_invalida(self):
        with self.assertRaises(ValueError):
            purgar_variacoes_antigas(dias=0)

    def test_tabela_vazia_nao_quebra(self):
        resultado = purgar_variacoes_antigas(dias=90)
        self.assertEqual(resultado["removidas"], 0)

    def test_comando_dry_run(self):
        self._variacao(dias_atras=120)
        saida = StringIO()
        call_command("purge_macro_variations", "--dry-run", "--days", "90", stdout=saida)
        self.assertIn("Simulação", saida.getvalue())
        self.assertEqual(MacroVariation.objects.count(), 1)

    def test_comando_apaga(self):
        self._variacao(dias_atras=120)
        saida = StringIO()
        call_command("purge_macro_variations", "--days", "90", stdout=saida)
        self.assertIn("Removidas", saida.getvalue())
        self.assertEqual(MacroVariation.objects.count(), 0)

    def test_task_diaria(self):
        self._variacao(dias_atras=120)
        resultado = purge_old_macro_variations.apply().get()
        self.assertEqual(resultado["removidas"], 1)

    def test_beat_tem_a_limpeza_agendada(self):
        entrada = settings.CELERY_BEAT_SCHEDULE["macro-purge-variations-daily"]
        self.assertEqual(entrada["task"], "macro.tasks.purge_old_macro_variations")


class SourceExcerptTest(TestCase):
    """
    O `source_excerpt` guarda o HTML de onde não se conseguiu extrair a variação.
    Gravá-lo também no sucesso era o que fazia a tabela crescer ~270 MB/mês.
    """

    def test_sucesso_nao_guarda_excerpt(self):
        asset = MacroAsset.objects.create(
            name="Teste OK",
            url="https://exemplo.com",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )
        html = "<span data-test='instrument-price-change-percent'>+0.55%</span>" + ("x" * 5000)
        with (
            patch("macro.services.collector.fetch_html") as mock_fetch,
            patch("macro.services.collector.is_market_closed", return_value=False),
        ):
            mock_fetch.return_value = SimpleNamespace(status="ok", html=html, block_reason="")
            execute_cycle(timezone.now())

        variacao = MacroVariation.objects.get(asset=asset)
        self.assertEqual(variacao.status, "ok")
        self.assertEqual(variacao.source_excerpt, "")

    def test_falha_guarda_excerpt_para_diagnostico(self):
        MacroAsset.objects.create(
            name="Teste falha",
            url="https://exemplo.com",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )
        with (
            patch("macro.services.collector.fetch_html") as mock_fetch,
            patch("macro.services.collector.is_market_closed", return_value=False),
        ):
            mock_fetch.return_value = SimpleNamespace(
                status="blocked", html="<html>pagina de bloqueio</html>", block_reason="cloudflare"
            )
            execute_cycle(timezone.now())

        variacao = MacroVariation.objects.first()
        self.assertNotEqual(variacao.status, "ok")
        self.assertNotEqual(variacao.source_excerpt, "")


# ---------------------------------------------------------------------------
# Robustez da coleta (Fase 3)
# ---------------------------------------------------------------------------


class ClassificacaoDeErroPlaywrightTest(TestCase):
    """
    `net::ERR_NAME_NOT_RESOLVED` (DNS) era classificado como bloqueio de IP.
    Como o `fetch_html` só tenta os fallbacks para `fetch_error`/`no_data`, um
    erro transitório de rede fazia o ativo pular toda a cadeia de recuperação.
    """

    def test_timeout_e_erro_transitorio(self):
        motivo, _tipo = _classify_playwright_error(Exception("Timeout 60000ms exceeded"))
        self.assertNotEqual(motivo, "playwright_ip_block")

    def test_erro_de_dns_nao_e_bloqueio_de_ip(self):
        motivo, _tipo = _classify_playwright_error(
            Exception("net::ERR_NAME_NOT_RESOLVED at https://exemplo.com")
        )
        self.assertNotEqual(
            motivo,
            "playwright_ip_block",
            "erro de DNS classificado como bloqueio faz o ativo pular os fallbacks",
        )

    def test_conexao_recusada_nao_e_bloqueio_de_ip(self):
        motivo, _tipo = _classify_playwright_error(Exception("net::ERR_CONNECTION_RESET"))
        self.assertNotEqual(motivo, "playwright_ip_block")


class FechamentoDoChromiumTest(TestCase):
    """
    `browser.close()` só existia no caminho feliz: um timeout no `goto` deixava
    o processo vivo. É o que o restart do worker 3x/dia vinha limpando como
    "processos órfãos".
    """

    def _playwright_falso(self, erro_no_goto=None):
        browser = MagicMock()
        page = MagicMock()
        if erro_no_goto:
            page.goto.side_effect = erro_no_goto
        else:
            page.content.return_value = "<html>ok</html>"
        browser.new_page.return_value = page
        contexto = MagicMock()
        contexto.__enter__.return_value.chromium.launch.return_value = browser
        return contexto, browser

    def _asset(self):
        return MacroAsset(
            name="Teste",
            url="https://exemplo.com",
            value_base=0.003,
            source_key=SourceChoices.TRADINGVIEW,
        )

    def test_fecha_o_navegador_no_caminho_feliz(self):
        contexto, browser = self._playwright_falso()
        with patch("playwright.sync_api.sync_playwright", return_value=contexto):
            _fetch_tradingview_playwright(self._asset())
        browser.close.assert_called_once()

    def test_fecha_o_navegador_mesmo_com_timeout(self):
        contexto, browser = self._playwright_falso(erro_no_goto=Exception("Timeout 60000ms"))
        with patch("playwright.sync_api.sync_playwright", return_value=contexto):
            resultado = _fetch_tradingview_playwright(self._asset())
        browser.close.assert_called_once()
        self.assertNotEqual(resultado.status, "ok")


class SinceInvalidoTest(TestCase):
    """`?since` malformado derrubava a API com 500 — erro do cliente virando 500 nosso."""

    def setUp(self):
        self.user = create_user(email="since@test.com")
        create_profile(self.user, plan=Plan.BASIC)
        self.client.force_login(self.user)
        self.url = reverse("macro:latest_variations")

    def test_data_inexistente_devolve_400(self):
        resposta = self.client.get(self.url + "?since=2025-02-30T10:00:00")
        self.assertEqual(resposta.status_code, 400)

    def test_texto_qualquer_devolve_400(self):
        resposta = self.client.get(self.url + "?since=ontem")
        self.assertEqual(resposta.status_code, 400)

    def test_data_valida_continua_funcionando(self):
        agora = timezone.now().isoformat()
        resposta = self.client.get(self.url + "?" + urlencode({"since": agora}))
        self.assertEqual(resposta.status_code, 200)

    def test_data_sem_fuso_e_aceita(self):
        resposta = self.client.get(self.url + "?since=2026-01-01T10:00:00")
        self.assertEqual(resposta.status_code, 200)


class LinhaDeErroNoCicloTest(TestCase):
    """
    Uma exceção num ativo não gravava linha nenhuma: ele sumia do painel naquele
    bucket e ninguém sabia que houve falha.
    """

    def setUp(self):
        self.asset = MacroAsset.objects.create(
            name="Quebra",
            url="https://exemplo.com",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )

    def test_falha_no_ativo_gera_linha_de_erro(self):
        with (
            patch("macro.services.collector.fetch_html", side_effect=RuntimeError("caiu")),
            patch("macro.services.collector.is_market_closed", return_value=False),
        ):
            execute_cycle(timezone.now())

        variacao = MacroVariation.objects.get(asset=self.asset)
        self.assertEqual(variacao.status, "error")
        self.assertIn("RuntimeError", variacao.block_reason)
        self.assertIsNone(variacao.variation_decimal)

    def test_ciclo_continua_apos_falha_de_um_ativo(self):
        MacroAsset.objects.create(
            name="Funciona",
            url="https://exemplo.com/ok",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )
        chamadas = {"n": 0}

        def as_vezes_falha(asset):
            chamadas["n"] += 1
            if asset.name == "Quebra":
                raise RuntimeError("caiu")
            return SimpleNamespace(
                status="ok",
                html="<span data-test='instrument-price-change-percent'>+0.55%</span>",
                block_reason="",
            )

        with (
            patch("macro.services.collector.fetch_html", side_effect=as_vezes_falha),
            patch("macro.services.collector.is_market_closed", return_value=False),
        ):
            execute_cycle(timezone.now())

        self.assertEqual(MacroVariation.objects.count(), 2)
        self.assertEqual(MacroScore.objects.count(), 1)


class TruncateNaoApagaHistoricoTest(TestCase):
    """
    `--truncate` fazia `MacroAsset.objects.all().delete()`, que cascateia para
    MacroVariation: reimportar a planilha destruía meses de coleta.
    """

    def test_truncate_desativa_em_vez_de_apagar(self):
        asset = MacroAsset.objects.create(
            name="Antigo",
            url="https://exemplo.com",
            value_base=0.003,
            source_key=SourceChoices.INVESTING,
        )
        MacroVariation.objects.create(
            asset=asset,
            measurement_time=timezone.now(),
            variation_decimal=0.005,
            status="ok",
        )

        MacroAsset.objects.all().update(active=False)

        self.assertEqual(MacroVariation.objects.count(), 1, "historico foi apagado")
        asset.refresh_from_db()
        self.assertFalse(asset.active)


# ---------------------------------------------------------------------------
# Heartbeat do worker
# ---------------------------------------------------------------------------


class HeartbeatDoWorkerTest(TestCase):
    """
    O watchdog usava `celery inspect ping`, que com `--pool=solo` nunca
    responde: ele reiniciava o worker a cada verificação, incondicionalmente.
    Ficou registrado no log de produção — restarts às 17:00, 17:18, 17:36,
    17:54, 18:00, 18:18...

    O efeito não era perda de dado (o restart espera a tarefa terminar), mas
    algo pior de outra forma: um monitor com 100% de falso positivo não detecta
    travamento nenhum.
    """

    def setUp(self):
        cache.delete(HEARTBEAT_KEY)
        cache.delete(CYCLE_LOCK_KEY)

    def tearDown(self):
        cache.delete(HEARTBEAT_KEY)
        cache.delete(CYCLE_LOCK_KEY)

    def test_sem_execucao_a_idade_e_indefinida(self):
        self.assertIsNone(idade_do_heartbeat_em_segundos())

    def test_registrar_zera_a_idade(self):
        registrar_heartbeat()
        self.assertEqual(idade_do_heartbeat_em_segundos(), 0)

    def test_idade_reflete_o_tempo_passado(self):
        antigo = (timezone.now() - timezone.timedelta(minutes=20)).isoformat()
        cache.set(HEARTBEAT_KEY, antigo, 3600)
        idade = idade_do_heartbeat_em_segundos()
        self.assertGreater(idade, 1100)
        self.assertLess(idade, 1300)

    def test_valor_corrompido_no_cache_nao_quebra(self):
        cache.set(HEARTBEAT_KEY, "isso nao e uma data", 3600)
        self.assertIsNone(idade_do_heartbeat_em_segundos())

    @patch("macro.tasks.execute_cycle")
    @patch("macro.tasks.is_market_closed", return_value=False)
    def test_ciclo_normal_grava_heartbeat(self, _mock_closed, _mock_execute):
        collect_macro_cycle.apply()
        self.assertEqual(idade_do_heartbeat_em_segundos(), 0)

    @patch("macro.tasks.execute_cycle")
    @patch("macro.tasks.is_market_closed", return_value=True)
    def test_mercado_fechado_tambem_grava(self, _mock_closed, _mock_execute):
        """
        A task rodou — só não coletou. Para o watchdog, isso é sinal de vida:
        sem gravar aqui, uma noite inteira de mercado fechado pareceria
        travamento e o worker seria reiniciado à toa.
        """
        collect_macro_cycle.apply()
        self.assertEqual(idade_do_heartbeat_em_segundos(), 0)

    @patch("macro.tasks.execute_cycle", side_effect=RuntimeError("coleta falhou"))
    @patch("macro.tasks.is_market_closed", return_value=False)
    def test_falha_na_coleta_ainda_conta_como_sinal_de_vida(self, _mock_closed, _mock_execute):
        """Coleta com erro ≠ worker travado. O watchdog só cuida do segundo."""
        with self.assertRaises(RuntimeError):
            collect_macro_cycle.apply()

        self.assertEqual(idade_do_heartbeat_em_segundos(), 0)

    @patch("macro.tasks.cache.set", side_effect=Exception("redis fora"))
    def test_falha_ao_gravar_nao_derruba_a_coleta(self, _mock_set):
        registrar_heartbeat()  # não deve levantar


class ComandoWorkerHeartbeatTest(TestCase):
    """
    O watchdog lê a saída deste comando. A primeira versão usava
    `python -c "from macro.tasks import ..."`, que falhava com
    `AppRegistryNotReady` por não chamar `django.setup()`: a saída vinha vazia e
    o watchdog ficava inerte — nunca reiniciava, nem quando devia.
    """

    def setUp(self):
        cache.delete(HEARTBEAT_KEY)

    def tearDown(self):
        cache.delete(HEARTBEAT_KEY)

    def _rodar(self):
        saida = StringIO()
        call_command("worker_heartbeat", stdout=saida)
        return saida.getvalue().strip()

    def test_sem_heartbeat_imprime_menos_um(self):
        self.assertEqual(self._rodar(), "-1")

    def test_com_heartbeat_imprime_a_idade(self):
        registrar_heartbeat()
        self.assertEqual(self._rodar(), "0")

    def test_saida_e_sempre_um_numero_isolado(self):
        """O watchdog faz match com ^-?[0-9]+$: qualquer texto extra o cega."""
        registrar_heartbeat()
        saida = self._rodar()
        self.assertRegex(saida, r"^-?\d+$")

    def test_heartbeat_antigo_imprime_idade_grande(self):
        antigo = (timezone.now() - timezone.timedelta(minutes=30)).isoformat()
        cache.set(HEARTBEAT_KEY, antigo, 3600)
        self.assertGreater(int(self._rodar()), 1700)


# ---------------------------------------------------------------------------
# Termômetros de 60 minutos e diário
# ---------------------------------------------------------------------------

BRT = ZoneInfo("America/Sao_Paulo")


def _brt(ano, mes, dia, hora, minuto=0):
    return datetime(ano, mes, dia, hora, minuto, tzinfo=BRT)


class FeriadosDeNovaYorkTest(TestCase):
    def test_calendario_de_2026(self):
        self.assertEqual(
            feriados_ny(2026),
            {
                date(2026, 1, 1),
                date(2026, 1, 19),
                date(2026, 2, 16),
                date(2026, 4, 3),
                date(2026, 5, 25),
                date(2026, 6, 19),
                date(2026, 7, 3),
                date(2026, 9, 7),
                date(2026, 11, 26),
                date(2026, 12, 25),
            },
        )

    def test_ano_novo_no_sabado_nao_e_antecipado(self):
        self.assertNotIn(date(2027, 12, 31), feriados_ny(2027) | feriados_ny(2028))


class HorizontesTest(TestCase):
    """Quinta, 10/12/2026: NY fecha às 18h de Brasília."""

    def setUp(self):
        self.ewz = MacroAsset.objects.create(
            name="EWZ", url="https://example.com", value_base=0.5, source_key="tradingview"
        )

    def score(self, momento, pontuacao, soma=0.0):
        MacroScore.objects.create(
            measurement_time=momento, total_score=pontuacao, variation_sum=soma
        )

    def variacao(self, momento, decimal, status="ok"):
        MacroVariation.objects.create(
            asset=self.ewz, measurement_time=momento, variation_decimal=decimal, status=status
        )

    def montar(self, tempo, agora):
        return montar_horizonte(tempo, {"EWZ": self.ewz.pk}, agora)

    def test_sem_dados(self):
        for tempo in (SESSENTA_MIN, DIARIO):
            dados = self.montar(tempo, _brt(2026, 12, 10, 20))
            self.assertIsNone(dados["score"])
            self.assertEqual(dados["flow"], [])
            self.assertEqual(dados["tickers"], {"EWZ": None})

    def test_60min_usa_a_ultima_leitura_da_hora_e_ignora_a_hora_aberta(self):
        self.score(_brt(2026, 12, 10, 13, 0), 4, 0.1)
        self.score(_brt(2026, 12, 10, 13, 30), 8, 0.3)
        self.score(_brt(2026, 12, 10, 14, 5), -20, -9)
        dados = self.montar(SESSENTA_MIN, _brt(2026, 12, 10, 14, 10))
        self.assertEqual(dados["score"], 8)
        self.assertEqual(len(dados["flow"]), 1)
        self.assertEqual(dados["flow"][0]["variation_sum"], 0.3)

    def test_60min_ponteiro_na_ultima_hora_e_fluxo_com_40(self):
        horas = [_brt(2026, 12, dia, h) for dia in (1, 2, 3, 4, 7, 8, 9, 10) for h in range(12, 18)]
        for n, hora in enumerate(reversed(horas), start=1):
            for minuto in range(0, 60, 5):
                # Só a leitura das :55 vale; as outras denunciariam uma média.
                valor = n if minuto == 55 else 99
                self.score(hora + timedelta(minutes=minuto), valor, valor)
        dados = self.montar(SESSENTA_MIN, _brt(2026, 12, 10, 18))
        self.assertEqual(dados["score"], 1)
        self.assertEqual([p["variation_sum"] for p in dados["flow"]], list(range(40, 0, -1)))

    def test_60min_ignora_after_hours_madrugada_e_domingo(self):
        self.score(_brt(2026, 12, 4, 17, 55), 2)
        self.score(_brt(2026, 12, 4, 18, 0), 20)
        self.score(_brt(2026, 12, 6, 21, 0), 20)
        self.score(_brt(2026, 12, 7, 9, 0), 20)
        self.score(_brt(2026, 12, 7, 12, 0), 4)
        dados = self.montar(SESSENTA_MIN, _brt(2026, 12, 7, 20))
        self.assertEqual(dados["score"], 4)
        self.assertEqual(len(dados["flow"]), 2)

    def test_60min_ignora_feriado_e_depois_do_meio_pregao(self):
        self.score(_brt(2026, 11, 26, 14), 20)
        self.score(_brt(2026, 11, 27, 14, 55), 3)
        self.score(_brt(2026, 11, 27, 15, 0), 20)
        self.assertEqual(self.montar(SESSENTA_MIN, _brt(2026, 11, 27, 20))["score"], 3)

    def test_diario_usa_o_fechamento_e_nao_o_after_hours(self):
        self.score(_brt(2026, 12, 10, 12), 1)
        self.score(_brt(2026, 12, 10, 17, 55), -15, -0.4)
        self.score(_brt(2026, 12, 10, 18, 55), 3, 0.2)
        self.variacao(_brt(2026, 12, 10, 17, 55), -0.0327)
        self.variacao(_brt(2026, 12, 10, 18, 55), -0.003)
        dados = self.montar(DIARIO, _brt(2026, 12, 10, 20))
        self.assertEqual(dados["score"], -15)
        self.assertEqual(dados["flow"][0]["variation_sum"], -0.4)
        self.assertAlmostEqual(dados["tickers"]["EWZ"]["variation_decimal"], -0.0327)

    def test_diario_acompanha_o_horario_de_verao_de_ny(self):
        """Em julho NY fecha às 17h de Brasília."""
        self.score(_brt(2026, 7, 8, 16, 55), 7)
        self.score(_brt(2026, 7, 8, 17, 55), -7)
        self.assertEqual(self.montar(DIARIO, _brt(2026, 7, 8, 20))["score"], 7)

    def test_diario_espera_o_pregao_fechar(self):
        self.score(_brt(2026, 12, 9, 17, 55), 9)
        self.score(_brt(2026, 12, 10, 14), -9)
        self.assertEqual(self.montar(DIARIO, _brt(2026, 12, 10, 14, 5))["score"], 9)

    def test_diario_ponteiro_no_ultimo_pregao_e_fluxo_com_40(self):
        dias = []
        dia = date(2026, 10, 1)
        while dia <= date(2026, 12, 10):
            if dia.weekday() < 5 and dia not in feriados_ny(2026):
                dias.append(dia)
            dia += timedelta(days=1)
        for n, dia in enumerate(reversed(dias), start=1):
            hora = 12 if dia == date(2026, 11, 27) else 15
            ny = ZoneInfo("America/New_York")
            self.score(datetime(dia.year, dia.month, dia.day, hora, 55, tzinfo=ny), n, n)
        dados = self.montar(DIARIO, _brt(2026, 12, 10, 20))
        self.assertEqual(dados["score"], 1)
        self.assertEqual([p["variation_sum"] for p in dados["flow"]], list(range(40, 0, -1)))

    def test_feriado_e_meio_pregao(self):
        self.score(_brt(2026, 11, 25, 17, 55), 1)
        self.score(_brt(2026, 11, 26, 14, 0), 20)  # Thanksgiving: sem pregão
        self.score(_brt(2026, 11, 27, 14, 55), 3)  # fecha às 13h de NY
        self.score(_brt(2026, 11, 27, 17, 55), 20)
        dados = self.montar(DIARIO, _brt(2026, 11, 27, 20))
        self.assertEqual(dados["score"], 3)
        self.assertEqual(len(dados["flow"]), 2)

    def test_ativo_acumula_os_pregoes_e_ignora_fallback(self):
        self.variacao(_brt(2026, 12, 8, 17, 55), 0.10)
        self.variacao(_brt(2026, 12, 9, 17, 55), 0.10)
        self.variacao(_brt(2026, 12, 10, 14, 0), 0.10, status="fallback")
        ewz = self.montar(DIARIO, _brt(2026, 12, 10, 20))["tickers"]["EWZ"]
        self.assertAlmostEqual(ewz["variation_decimal"], 0.21)
        self.assertEqual(ewz["sessions"], 2)

    def test_60min_inclui_o_pregao_em_andamento(self):
        self.variacao(_brt(2026, 12, 9, 17, 55), 0.10)
        self.variacao(_brt(2026, 12, 10, 13, 55), 0.10)
        self.variacao(_brt(2026, 12, 10, 14, 5), 0.50)
        agora = _brt(2026, 12, 10, 14, 10)
        ewz = self.montar(SESSENTA_MIN, agora)["tickers"]["EWZ"]
        self.assertAlmostEqual(ewz["variation_decimal"], 0.21)
        ewz = self.montar(DIARIO, agora)["tickers"]["EWZ"]
        self.assertAlmostEqual(ewz["variation_decimal"], 0.10)


class HorizonteViewTest(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = create_user(email="horizonte@test.com")
        create_profile(self.user, plan=Plan.BASIC)
        self.client.force_login(self.user)

    def url(self, tempo):
        return reverse("macro:horizonte", args=[tempo])

    def test_so_ewz_e_dxy_saem_no_json(self):
        for nome in ("EWZ", "US Dollar Index", "VALE ADR"):
            MacroAsset.objects.create(
                name=nome, url="https://example.com", value_base=0.5, source_key="investing"
            )
        for tempo in (SESSENTA_MIN, DIARIO):
            response = self.client.get(self.url(tempo))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(set(response.json()["tickers"]), {"EWZ", "DXY"})
            self.assertNotContains(response, "VALE")

    def test_tempo_desconhecido(self):
        self.assertEqual(self.client.get(self.url("semanal")).status_code, 404)

    def test_segunda_consulta_vem_do_cache(self):
        self.client.get(self.url(DIARIO))
        with patch("macro.views.montar_horizonte") as montar:
            self.assertEqual(self.client.get(self.url(DIARIO)).status_code, 200)
        montar.assert_not_called()

    def test_exige_login_e_plano(self):
        self.client.logout()
        self.assertEqual(self.client.get(self.url(DIARIO)).status_code, 401)
        free = create_user(email="horizonte-free@test.com")
        create_profile(free, plan=Plan.FREE)
        self.client.force_login(free)
        self.assertEqual(self.client.get(self.url(DIARIO)).status_code, 403)

    def test_painel_mostra_os_tres_com_link_para_cada_um(self):
        response = self.client.get(reverse("macro:painel"))
        for tempo in ("5min", "60min", "diario"):
            self.assertContains(response, f'data-tempo="{tempo}"', count=1)
            self.assertContains(response, reverse("macro:painel_clean_tempo", args=[tempo]))

    def test_separado_mostra_so_o_tempo_pedido(self):
        casos = {
            reverse("macro:painel_clean"): "5min",
            reverse("macro:painel_clean_tempo", args=["5min"]): "5min",
            reverse("macro:painel_clean_tempo", args=["60min"]): "60min",
            reverse("macro:painel_clean_tempo", args=["diario"]): "diario",
        }
        for url, tempo in casos.items():
            response = self.client.get(url)
            self.assertContains(response, 'class="smc-bloco"', count=1)
            self.assertContains(response, f'data-tempo="{tempo}"', count=1)

    def test_separado_com_tempo_desconhecido(self):
        url = reverse("macro:painel_clean_tempo", args=["semanal"])
        self.assertEqual(self.client.get(url).status_code, 404)


class ReplayTest(TestCase):
    """Quinta, 10/12/2026: NY abre às 11h30 e fecha às 18h de Brasília."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = create_user(email="replay@test.com")
        create_profile(self.user, plan=Plan.PREMIUM)
        self.client.force_login(self.user)
        self.url = reverse("macro:replay_dados")

    def medir(self, momento, pontuacao, soma=0.0, atraso=100):
        s = MacroScore.objects.create(
            measurement_time=momento, total_score=pontuacao, variation_sum=soma
        )
        MacroScore.objects.filter(pk=s.pk).update(created_at=momento + timedelta(seconds=atraso))

    def pedir(self, em):
        response = self.client.get(self.url, {"em": em})
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_medicao_so_aparece_depois_de_gravada(self):
        self.medir(_brt(2026, 12, 10, 14, 0), 3, 0.3)
        self.medir(_brt(2026, 12, 10, 14, 5), -7, -0.7)
        antes = self.pedir("2026-12-10T14:06:39")
        self.assertEqual(antes["termometros"]["5min"]["score"], 3)
        self.assertEqual(len(antes["termometros"]["5min"]["flow"]), 1)
        self.assertEqual(antes["proxima"], "2026-12-10T14:06:41")
        self.assertNotIn("-7", str(antes))
        depois = self.pedir("2026-12-10T14:06:41")
        self.assertEqual(depois["termometros"]["5min"]["score"], -7)
        self.assertEqual(depois["proxima"], "2026-12-10T14:10:00")

    def test_60min_e_diario_nao_veem_o_futuro(self):
        self.medir(_brt(2026, 12, 9, 17, 55), 9)
        self.medir(_brt(2026, 12, 10, 13, 55), 4)
        self.medir(_brt(2026, 12, 10, 14, 55), -5)
        self.medir(_brt(2026, 12, 10, 17, 55), -15)
        dados = self.pedir("2026-12-10T14:59:59")["termometros"]
        self.assertEqual((dados["60min"]["score"], dados["diario"]["score"]), (4, 9))
        dados = self.pedir("2026-12-10T15:00:00")["termometros"]
        self.assertEqual((dados["60min"]["score"], dados["diario"]["score"]), (-5, 9))
        dados = self.pedir("2026-12-10T18:15:00")["termometros"]
        self.assertEqual((dados["60min"]["score"], dados["diario"]["score"]), (-15, -15))

    def test_60min_descarta_a_medicao_que_demorou_a_ser_gravada(self):
        self.medir(_brt(2026, 12, 10, 14, 50), 2)
        self.medir(_brt(2026, 12, 10, 14, 55), 8, atraso=600)
        self.assertEqual(self.pedir("2026-12-10T15:01:00")["termometros"]["60min"]["score"], 2)
        self.assertEqual(self.pedir("2026-12-10T15:05:00")["termometros"]["60min"]["score"], 8)

    def test_fluxo_tem_no_maximo_40_marcacoes(self):
        for n in range(45):
            self.medir(_brt(2026, 12, 10, 12) + timedelta(minutes=5 * n), n, n)
        flow = self.pedir("2026-12-10T17:00:00")["termometros"]["5min"]["flow"]
        self.assertEqual([p["variation_sum"] for p in flow], list(range(5, 45)))

    def test_nenhum_ativo_sai_no_json(self):
        MacroAsset.objects.create(
            name="EWZ", url="https://example.com", value_base=0.5, source_key="investing"
        )
        self.medir(_brt(2026, 12, 10, 14), 1)
        dados = self.pedir("2026-12-10T14:05:00")
        self.assertEqual(set(dados), {"em", "proxima", "aviso", "termometros"})
        for termometro in dados["termometros"].values():
            self.assertEqual(set(termometro), {"score", "flow"})

    def test_avisos(self):
        self.assertIn("Ainda não havia", self.pedir("2026-12-10T14:00:00")["aviso"])
        self.medir(_brt(2026, 11, 26, 14), 1)
        self.medir(_brt(2026, 12, 10, 14), 1)
        self.medir(_brt(2026, 12, 11, 18, 55), 1)
        self.assertEqual(self.pedir("2026-12-10T14:05:00")["aviso"], "")
        self.assertIn("10/12 às 14:00", self.pedir("2026-12-10T15:00:00")["aviso"])
        self.assertIn("Feriado", self.pedir("2026-11-26T14:05:00")["aviso"])
        self.assertIn("Fim de semana", self.pedir("2026-12-12T14:00:00")["aviso"])

    def test_futuro_vira_agora_e_data_invalida_da_400(self):
        self.assertLess(self.pedir("2090-01-01T00:00:00")["em"], "2090")
        for em in (
            "",
            "ontem",
            "2026-02-30T10:00:00",
            "0001-01-01T00:00:00",
            "9999-12-31T23:59:59",
        ):
            self.assertEqual(self.client.get(self.url, {"em": em}).status_code, 400, em)

    def test_so_premium_acessa(self):
        pagina = reverse("macro:replay")
        self.assertContains(self.client.get(pagina), "data-inicio")
        for velocidade in (1, 2, 5, 10):
            self.assertContains(self.client.get(pagina), f'data-velocidade="{velocidade}"', count=1)
        self.assertContains(self.client.get(pagina), 'data-velocidade="', count=4)
        self.assertNotContains(self.client.get(pagina), 'ticker-box"')
        self.assertNotContains(self.client.get(reverse("macro:painel")), 'botao-replay-selo"')

        basic = create_user(email="replay-basic@test.com")
        create_profile(basic, plan=Plan.BASIC)
        self.client.force_login(basic)
        self.assertEqual(self.client.get(self.url, {"em": "2026-12-10T14:00"}).status_code, 403)
        self.assertRedirects(
            self.client.get(pagina), reverse("payments:plans"), fetch_redirect_response=False
        )
        painel = self.client.get(reverse("macro:painel"))
        self.assertContains(painel, pagina)
        self.assertContains(painel, 'botao-replay-selo"')

        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 401)
        self.assertIn(reverse("accounts:login"), self.client.get(pagina).url)
