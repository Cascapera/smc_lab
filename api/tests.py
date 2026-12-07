"""Testes da API usada pelo app de celular."""

import tempfile
from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import Plan
from accounts.tests import create_profile, create_user
from macro.models import MacroAsset, MacroScore, MacroVariation
from payments.models import Payment, Store, Subscription, SubscriptionStatus
from payments.services.mercadopago import cancel_preapproval
from trades.analytics import compute_user_dashboard
from trades.forms import TradeForm
from trades.models import Trade
from trades.services.analytics_ia import combinacoes, resultado_sobre_ganho_tecnico
from trades.tests import create_trade, valid_trade_data

from .models import DeviceToken

User = get_user_model()

SENHA = "SenhaForte123"
PUSH = "ExponentPushToken[abc123]"


def trade_rapido(**extra) -> dict:
    return {
        "executed_at": timezone.now().isoformat(),
        "symbol": " winz26 ",
        "market": "indices",
        "direction": "buy",
        "quantity": "2",
        "result_type": "gain",
        "profit_amount": "150.00",
        **extra,
    }


class ApiTestCase(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = create_user()
        self.autenticar(self.user)

    def autenticar(self, user):
        self.refresh = RefreshToken.for_user(user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.refresh.access_token}")


class AutenticacaoTest(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.client.credentials()

    def entrar(self, email="User@Example.com ", senha=SENHA):
        return self.client.post(reverse("api:login"), {"email": email, "password": senha})

    def test_login_devolve_tokens_que_funcionam(self):
        resposta = self.entrar()
        self.assertEqual(resposta.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {resposta.data['access']}")
        eu = self.client.get(reverse("api:me"))
        self.assertEqual(eu.data["email"], self.user.email)
        self.assertEqual(eu.data["plan"], Plan.FREE)

    def test_senha_errada_e_conta_inativa(self):
        self.assertEqual(self.entrar(senha="errada").status_code, 400)
        User.objects.update(is_active=False)
        self.assertEqual(self.entrar().status_code, 400)

    def test_login_no_app_nao_derruba_o_site(self):
        self.client.post(
            reverse("accounts:login"), {"username": self.user.email, "password": SENHA}
        )
        antes = self.client.get(reverse("accounts:session_status")).json()
        self.client_class().post(
            reverse("api:login"), {"email": self.user.email, "password": SENHA}
        )
        depois = self.client.get(reverse("accounts:session_status"))
        self.assertEqual(depois.status_code, 200)
        self.assertEqual(depois.json(), antes)

    def test_sessao_do_site_nao_vale_na_api(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("api:me")).status_code, 401)

    @override_settings(RATELIMIT_ENABLE=True)
    def test_login_tem_limite_por_ip(self):
        codigos = [self.entrar(senha="errada").status_code for _ in range(6)]
        self.assertEqual(codigos, [400] * 5 + [429])

    def renovar(self):
        return self.client.post(reverse("api:refresh"), {"refresh": str(self.refresh)})

    def test_renovacao(self):
        resposta = self.renovar()
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("refresh", resposta.data)

    def test_trocar_a_senha_encerra_os_aparelhos(self):
        self.user.set_password("OutraSenha456")
        self.user.save()
        self.assertEqual(self.renovar().status_code, 401)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.refresh.access_token}")
        self.assertEqual(self.client.get(reverse("api:me")).status_code, 401)

    def test_renovacao_de_usuario_apagado_nao_da_500(self):
        self.user.delete()
        self.assertEqual(self.renovar().status_code, 401)

    def test_logout_encerra_token_e_push(self):
        self.autenticar(self.user)
        self.client.post(reverse("api:devices"), {"expo_push_token": PUSH, "platform": "android"})
        resposta = self.client.post(
            reverse("api:logout"), {"refresh": str(self.refresh), "expo_push_token": PUSH}
        )
        self.assertEqual(resposta.status_code, 204)
        self.assertFalse(DeviceToken.objects.get().active)
        self.assertEqual(self.renovar().status_code, 401)


class CadastroTest(ApiTestCase):
    def cadastrar(self, **extra):
        self.client.credentials()
        dados = {
            "email": "Novo@Example.com",
            "password": "Trader#2026x",
            "first_name": "Ana",
            "terms_accepted": True,
            "privacy_accepted": True,
            **extra,
        }
        return self.client.post(reverse("api:register"), dados, format="json")

    def test_cadastro_ja_entra(self):
        resposta = self.cadastrar()
        self.assertEqual(resposta.status_code, 201, resposta.data)
        novo = User.objects.get(email="novo@example.com")
        self.assertIsNotNone(novo.profile.terms_accepted_at)
        self.assertIn("access", resposta.data)

    def test_recusas(self):
        self.assertIn("email", self.cadastrar(email="USER@example.com").data)
        self.assertIn("password", self.cadastrar(password="123").data)
        self.assertIn("terms_accepted", self.cadastrar(terms_accepted=False).data)
        self.assertEqual(User.objects.count(), 1)


class TradeApiTest(ApiTestCase):
    url = "/api/v1/trades/"

    def test_registro_rapido_e_depois_completa(self):
        resposta = self.client.post(self.url, trade_rapido(), format="json")
        self.assertEqual(resposta.status_code, 201, resposta.data)
        self.assertEqual(resposta.data["symbol"], "WINZ26")
        self.assertFalse(resposta.data["is_complete"])
        self.assertEqual(set(resposta.data["missing_details"]), set(Trade.DETAIL_FIELDS))

        detalhes = {c: v for c, v in valid_trade_data().items() if c in Trade.DETAIL_FIELDS}
        resposta = self.client.patch(f"{self.url}{resposta.data['id']}/", detalhes, format="json")
        self.assertTrue(resposta.data["is_complete"], resposta.data)

    def test_campos_basicos_continuam_obrigatorios(self):
        resposta = self.client.post(self.url, {}, format="json")
        self.assertEqual(
            set(resposta.data),
            {
                "executed_at",
                "symbol",
                "market",
                "direction",
                "quantity",
                "result_type",
                "profit_amount",
            },
        )

    def test_nao_acessa_trade_de_outro_aluno(self):
        alheio = create_trade(create_user("outro@example.com"), is_public=True)
        url = f"{self.url}{alheio.pk}/"
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.patch(url, {"symbol": "X"}).status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertEqual(self.client.get(f"{url}screenshot/").status_code, 404)
        self.assertEqual(self.client.get(self.url).data["count"], 0)

    def test_filtro_de_incompletos(self):
        create_trade(self.user)
        self.client.post(self.url, trade_rapido(), format="json")
        Trade.objects.filter(symbol="PETR4").update(is_complete=True)
        resposta = self.client.get(self.url, {"incomplete": "true"})
        self.assertEqual([t["symbol"] for t in resposta.data["results"]], ["WINZ26"])

    def test_captura(self):
        with tempfile.TemporaryDirectory() as pasta, override_settings(MEDIA_ROOT=pasta):
            arquivo = SimpleUploadedFile("print.png", png_valido(), "image/png")
            resposta = self.client.post(
                self.url, trade_rapido(screenshot=arquivo, is_public="true"), format="multipart"
            )
            self.assertEqual(resposta.status_code, 201, resposta.data)
            # Booleano ausente em multipart não pode virar "não anônimo".
            self.assertTrue(resposta.data["display_as_anonymous"])
            imagem = self.client.get(resposta.data["screenshot_url"])
            self.assertEqual(b"".join(imagem.streaming_content), png_valido())
            grande = SimpleUploadedFile("g.png", png_valido() + b"0" * 1024 * 1024, "image/png")
            resposta = self.client.post(
                self.url, trade_rapido(screenshot=grande), format="multipart"
            )
            self.assertIn("screenshot", resposta.data)

    def test_opcoes(self):
        resposta = self.client.get(f"{self.url}choices/")
        self.assertIn({"value": "fvg", "label": "FVG"}, resposta.data["setup"])


def png_valido() -> bytes:
    from io import BytesIO

    from PIL import Image

    saida = BytesIO()
    Image.new("RGB", (2, 2)).save(saida, "PNG")
    return saida.getvalue()


class TradeIncompletoNoSiteTest(ApiTestCase):
    """O registro rápido não pode distorcer nem quebrar o que o site já faz."""

    def setUp(self):
        super().setUp()
        self.client.post("/api/v1/trades/", trade_rapido(profit_amount="900"), format="json")
        self.rapido = Trade.objects.get()

    def test_formulario_do_site_exige_os_detalhes(self):
        dados = {c: v for c, v in valid_trade_data().items() if c not in Trade.DETAIL_FIELDS}
        form = TradeForm(dados, instance=self.rapido)
        self.assertEqual(set(form.errors), set(Trade.DETAIL_FIELDS))

    def test_painel_smc_tem_uma_opcao_vazia_so(self):
        vazias = [c for c in TradeForm().fields["smc_panel"].choices if c[0] == ""]
        self.assertEqual(vazias, [("", "Selecione")])

    def test_relatorios_comparam_a_mesma_base(self):
        dados = {**valid_trade_data(), "profit_amount": "100", "technical_gain": "200"}
        form = TradeForm(dados)
        self.assertTrue(form.is_valid(), form.errors)
        form.instance.user = self.user
        completo = form.save()

        trades = Trade.objects.filter(user=self.user)
        self.assertEqual(resultado_sobre_ganho_tecnico(trades), 50.0)
        melhores, _, _ = combinacoes(trades)
        self.assertEqual([m["total"] for m in melhores], [completo.profit_amount])
        rotulos = {linha["label"] for linha in compute_user_dashboard(self.user)["by_setup"]}
        self.assertIn("Não informado", rotulos)

    def test_paginas_do_site_abrem(self):
        create_profile(self.user, plan=Plan.PREMIUM_PLUS)
        User.objects.update(is_staff=True, is_superuser=True)
        self.client.force_login(self.user)
        for nome in (
            "dashboard",
            "dashboard_advanced",
            "dashboard_global",
            "analytics_ia",
            "analytics_ia_global",
        ):
            self.assertEqual(self.client.get(reverse(f"trades:{nome}")).status_code, 200, nome)
        url = reverse("trades:trade_edit", args=[self.rapido.pk])
        self.assertEqual(self.client.get(url).status_code, 200)


class ResumoTest(ApiTestCase):
    def test_resumo_do_mes(self):
        create_trade(self.user, profit_amount=Decimal("100"))
        create_trade(
            self.user,
            profit_amount=Decimal("-40"),
            result_type="loss",
            executed_at=timezone.now() - timedelta(days=40),
        )
        dados = self.client.get(reverse("api:summary")).data
        self.assertEqual(
            dados["month"], {"total_trades": 1, "total_profit": 100.0, "win_rate": 100.0}
        )
        self.assertEqual(dados["summary"]["total_trades"], 2)


class DashboardApiTest(ApiTestCase):
    def setUp(self):
        super().setUp()
        create_trade(self.user, profit_amount=Decimal("100"))
        create_trade(self.user, profit_amount=Decimal("-40"), result_type="loss")

    def test_free_e_basic_recebem_so_o_resumo(self):
        for plano in (Plan.FREE, Plan.BASIC):
            with self.subTest(plano=plano):
                create_profile(self.user, plan=plano)
                dados = self.client.get(reverse("api:dashboard")).json()
                self.assertIsNone(dados["advanced"])
                self.assertEqual(dados["summary"]["total_trades"], 2)
                self.assertEqual(
                    [item["label"] for item in dados["result_distribution"]],
                    ["Gain", "Loss", "Break even"],
                )
                self.assertEqual(dados["by_market"][0]["count"], 2)
                self.assertIsInstance(dados["by_market"][0]["avg_profit"], float)
                self.assertNotIn("drawdown", str(dados))

    def test_premium_recebe_o_avancado(self):
        create_profile(self.user, plan=Plan.PREMIUM)
        avancado = self.client.get(reverse("api:dashboard")).json()["advanced"]
        self.assertEqual(avancado["profit_factor"], 2.5)
        self.assertEqual(avancado["longest_win_streak"], 1)
        self.assertEqual(len(avancado["tables"]), 7)
        self.assertEqual(avancado["tables"][0]["title"], "Por setup")
        self.assertEqual(avancado["tables"][0]["rows"][0]["count"], 2)

    def test_sem_perdas_fator_de_lucro_vem_nulo(self):
        Trade.objects.filter(profit_amount__lt=0).delete()
        create_profile(self.user, plan=Plan.PREMIUM_PLUS)
        avancado = self.client.get(reverse("api:dashboard")).json()["advanced"]
        self.assertIsNone(avancado["profit_factor"])

    def test_exige_login(self):
        self.client.credentials()
        self.assertEqual(self.client.get(reverse("api:dashboard")).status_code, 401)


class MacroApiTest(ApiTestCase):
    def test_exige_plano(self):
        self.assertEqual(self.client.get(reverse("api:macro")).status_code, 403)

    def test_so_revela_ewz_e_dxy_do_ciclo_mais_recente(self):
        create_profile(self.user, plan=Plan.BASIC)
        self.assertEqual(self.client.get(reverse("api:macro")).data["variations"], [])

        agora = timezone.now()
        for nome in ("VALE ADR", "US Dollar Index", "iShares MSCI Brazil"):
            ativo = MacroAsset.objects.create(
                name=nome, url="https://example.com", value_base=1, source_key="investing"
            )
            for minutos, valor in ((5, 1.0), (0, 2.0)):
                MacroVariation.objects.create(
                    asset=ativo,
                    measurement_time=agora - timedelta(minutes=minutos),
                    variation_decimal=valor,
                    status="ok",
                )
        MacroScore.objects.create(measurement_time=agora, total_score=3, variation_sum=1.5)
        resposta = self.client.get(reverse("api:macro"))
        self.assertEqual(
            [(v["asset"], v["variation_decimal"]) for v in resposta.data["variations"]],
            [("EWZ", 2.0), ("DXY", 2.0)],
        )
        self.assertEqual(resposta.data["scores"][0]["total_score"], 3)
        self.assertNotContains(resposta, "VALE")


@override_settings(REVENUECAT_SECRET_KEY="sk", REVENUECAT_WEBHOOK_TOKEN="segredo")
class AssinaturaPelaLojaTest(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.compras = {}
        consulta = patch("payments.services.stores.fetch_subscriber", side_effect=self.consultar)
        self.consulta = consulta.start()
        self.addCleanup(consulta.stop)
        self.url = reverse("api:subscription")
        self.codigo = self.client.get(self.url).data["app_user_id"]

    def consultar(self, _codigo):
        return {
            "entitlements": {
                plano: {"expires_date": compra["expires_date"], "product_identifier": plano}
                for plano, compra in self.compras.items()
            },
            "subscriptions": self.compras,
        }

    def comprar(self, plano, dias=30, store="play_store", **extra):
        fim = timezone.now() + timedelta(days=dias)
        self.compras[plano] = {"expires_date": fim.isoformat(), "store": store, **extra}
        return self.client.post(self.url)

    def plano(self):
        self.user.profile.refresh_from_db()
        return self.user.profile.active_plan()

    def avisar(self, token="segredo", **evento):
        # Cliente à parte: o da API trocaria o cabeçalho pelo login do aluno.
        return Client().post(
            reverse("payments:store_webhook"),
            {"event": {"app_user_id": self.codigo, **evento}},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def test_compra_libera_e_o_fim_da_assinatura_tira(self):
        resposta = self.comprar("premium")
        self.assertEqual(resposta.data["store"], Store.GOOGLE)
        self.assertTrue(resposta.data["can_purchase"])
        self.assertEqual(self.plano(), Plan.PREMIUM)

        self.compras.clear()
        self.assertEqual(self.avisar().status_code, 200)
        self.assertEqual(self.plano(), Plan.FREE)

    def test_o_codigo_do_aluno_nao_muda(self):
        self.assertEqual(self.client.get(self.url).data["app_user_id"], self.codigo)

    def test_troca_para_plano_menor_na_loja(self):
        """Sem isto, o assinante cairia para Free três dias depois da troca."""
        self.comprar("premium", dias=1)
        self.compras.clear()
        self.comprar("basic")
        self.assertEqual(self.plano(), Plan.BASIC)

    def test_trocar_de_plano_nao_aproveita_a_validade_do_antigo(self):
        self.comprar("basic", dias=365)
        self.compras.clear()
        self.comprar("premium", dias=30)
        self.assertEqual(self.plano(), Plan.PREMIUM)
        self.assertLess(self.user.profile.plan_expires_at, timezone.now() + timedelta(days=40))

    def test_nao_mexe_no_plano_maior_que_veio_do_site(self):
        create_profile(self.user, plan=Plan.PREMIUM_PLUS)
        self.assertFalse(self.client.get(self.url).data["can_purchase"])
        self.comprar("basic")
        self.assertEqual(self.plano(), Plan.PREMIUM_PLUS)
        self.compras.clear()
        self.avisar()
        self.assertEqual(self.plano(), Plan.PREMIUM_PLUS)

    def test_loja_de_teste_e_reembolso_nao_liberam(self):
        self.comprar("premium", store="test_store")
        self.assertEqual(self.plano(), Plan.FREE)
        self.comprar("premium", refunded_at="2026-12-01T00:00:00Z")
        self.assertEqual(self.plano(), Plan.FREE)

    def test_transferencia_para_outra_conta(self):
        self.comprar("premium")
        outra = create_user("outra@example.com")
        self.autenticar(outra)
        novo = self.client.get(self.url).data["app_user_id"]

        donos = {novo: self.consultar(novo)}
        self.consulta.side_effect = lambda codigo: donos.get(codigo, {})
        resposta = self.avisar(
            app_user_id=None, transferred_from=[self.codigo], transferred_to=[novo]
        )
        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(self.plano(), Plan.FREE)
        outra.profile.refresh_from_db()
        self.assertEqual(outra.profile.active_plan(), Plan.PREMIUM)

    def test_aviso_exige_o_token(self):
        self.assertEqual(self.avisar(token="errado").status_code, 401)
        with override_settings(REVENUECAT_WEBHOOK_TOKEN=""):
            self.assertEqual(self.avisar(token="").status_code, 401)

    def test_falha_na_consulta_pede_reenvio_e_mantem_o_plano(self):
        self.comprar("premium")
        self.consulta.side_effect = requests.ConnectionError
        self.assertEqual(self.avisar().status_code, 503)
        self.assertEqual(self.client.post(self.url).status_code, 503)
        self.assertEqual(self.plano(), Plan.PREMIUM)

    def test_aviso_de_id_desconhecido(self):
        self.assertEqual(self.avisar(app_user_id="$RCAnonymousID:abc").status_code, 200)


class AparelhoTest(ApiTestCase):
    def registrar(self, token=PUSH):
        return self.client.post(
            reverse("api:devices"), {"expo_push_token": token, "platform": "android"}
        )

    def test_token_muda_de_dono(self):
        self.assertEqual(self.registrar().status_code, 204)
        outro = create_user("outro@example.com")
        self.autenticar(outro)
        self.registrar()
        self.assertEqual(DeviceToken.objects.get().user, outro)

    def test_token_invalido(self):
        self.assertEqual(self.registrar("qualquer").status_code, 400)


class ExcluirContaTest(ApiTestCase):
    def excluir(self, senha=SENHA):
        return self.client.post(reverse("api:delete_account"), {"password": senha})

    def criar_assinatura(self):
        return Subscription.objects.create(
            user=self.user,
            plan=Plan.BASIC,
            plan_key="basic_monthly",
            status=SubscriptionStatus.PENDING,
            mp_preapproval_id="pre-1",
        )

    def test_apaga_dados_e_mantem_pagamentos(self):
        create_profile(self.user, phone="11999999999", discord_user_id="42")
        create_trade(self.user)
        Payment.objects.create(user=self.user, plan=Plan.BASIC, mp_payment_id="1")
        with (
            patch("discord_integration.tasks.remove_all_roles") as remover,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(self.excluir().status_code, 204)
        remover.assert_called_once_with("42")

        conta = User.objects.get(pk=self.user.pk)
        self.assertFalse(conta.is_active)
        self.assertNotIn("user@example.com", (conta.email, conta.username))
        self.assertEqual((conta.profile.phone, conta.profile.discord_user_id), ("", ""))
        self.assertFalse(Trade.objects.exists())
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(self.client.get(reverse("api:me")).status_code, 401)
        create_user()  # o e-mail fica livre para um novo cadastro

    def test_senha_errada_e_equipe(self):
        self.assertEqual(self.excluir("errada").status_code, 400)
        User.objects.update(is_staff=True)
        self.assertEqual(self.excluir().status_code, 403)
        self.assertTrue(User.objects.get().is_active)

    @patch("accounts.deletion.cancel_preapproval")
    @patch("accounts.deletion.fetch_preapproval", return_value={"status": "authorized"})
    def test_cancela_a_assinatura_que_esta_cobrando(self, _buscar, cancelar):
        self.criar_assinatura()
        self.assertEqual(self.excluir().status_code, 204)
        cancelar.assert_called_once_with("pre-1")

    @patch("accounts.deletion.fetch_preapproval", side_effect=requests.ConnectionError)
    def test_sem_cancelamento_a_conta_fica(self, _buscar):
        self.criar_assinatura()
        create_trade(self.user)
        self.assertEqual(self.excluir().status_code, 503)
        self.assertTrue(User.objects.get().is_active)
        self.assertEqual(Trade.objects.count(), 1)

    @override_settings(MERCADOPAGO_ACCESS_TOKEN="token")
    @patch("payments.services.mercadopago.requests.put")
    def test_cancelamento_precisa_ser_confirmado(self, put):
        put.return_value = Mock(json=lambda: {"status": "cancelled"})
        cancel_preapproval("pre-1")
        self.assertEqual(put.call_args.kwargs["json"], {"status": "canceled"})
        put.return_value = Mock(json=lambda: {"status": "authorized"})
        with self.assertRaises(RuntimeError):
            cancel_preapproval("pre-1")
