"""Basic só durante a promoção; Premium sempre; Free nunca."""

from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from accounts.models import Plan, Profile
from accounts.tests import create_user
from mcp_server.acesso import tem_acesso
from mcp_server.models import Promocao
from trades.tests import create_trade

from .base import ConectorTestCase

DIA = timedelta(days=1)
RECURSO = "Conecte seu Claude ou ChatGPT"


class PromocaoTest(ConectorTestCase):
    def acesso(self, plano):
        Profile.objects.update(plan=plano)
        self.user.refresh_from_db()
        return tem_acesso(self.user)

    def test_quem_entra_em_cada_periodo(self):
        agora = timezone.now()
        for nome, inicio, fim, basic in (
            ("futura", agora + DIA, None, False),
            ("aberta", agora - DIA, None, True),
            ("com fim marcado", agora - DIA, agora + DIA, True),
            ("encerrada", agora - 2 * DIA, agora - DIA, False),
        ):
            with self.subTest(nome):
                Promocao.objects.all().delete()
                Promocao.objects.create(inicio=inicio, fim=fim)
                acessos = [self.acesso(p) for p in Plan.values]
                self.assertEqual(acessos, [False, basic, True, True])

    def test_encerrar_corta_quem_ja_conectou_e_reabrir_devolve(self):
        promocao = Promocao.objects.create(inicio=timezone.now() - DIA)
        Profile.objects.update(plan=Plan.BASIC)
        self.conectar()
        create_trade(self.user)
        self.assertEqual(self.chamar("listar_operacoes")["total"], 1)
        promocao.fim = timezone.now()
        promocao.save()
        self.assertIn("planos Premium e Premium+", self.chamar("listar_operacoes"))
        promocao.fim = None
        promocao.save()
        self.assertEqual(self.chamar("listar_operacoes")["total"], 1)

    def test_textos_do_site_acompanham(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/pagamentos/planos/"), RECURSO, count=6)
        self.assertNotContains(self.client.get("/recursos/"), "Basic, Premium")
        Promocao.objects.create(inicio=timezone.now() - DIA)
        self.assertContains(self.client.get("/pagamentos/planos/"), RECURSO, count=8)
        self.assertContains(self.client.get("/recursos/"), "Basic, Premium e Premium+")

    def test_admin_encerra_pela_tela(self):
        promocao = Promocao.objects.create(inicio=timezone.now() - DIA)
        self.client.force_login(create_user("chefe@test.com", is_staff=True, is_superuser=True))
        self.assertEqual(self.acesso(Plan.BASIC), True)
        inicio, fim = (timezone.localtime(timezone.now() - d) for d in (DIA, timedelta(hours=1)))
        resposta = self.client.post(
            f"/admin/mcp_server/promocao/{promocao.pk}/change/",
            {
                "inicio_0": f"{inicio:%d/%m/%Y}",
                "inicio_1": f"{inicio:%H:%M:%S}",
                "fim_0": f"{fim:%d/%m/%Y}",
                "fim_1": f"{fim:%H:%M:%S}",
            },
        )
        self.assertEqual(resposta.status_code, 302)
        self.assertEqual(self.acesso(Plan.BASIC), False)

    def test_fim_antes_do_inicio(self):
        agora = timezone.now()
        with self.assertRaises(ValidationError):
            Promocao(inicio=agora, fim=agora - DIA).full_clean()
