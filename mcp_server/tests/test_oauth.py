"""Do registro ao refresh, como o Claude e o ChatGPT fazem."""

import base64
import json
from datetime import timedelta

from django.test import Client, override_settings
from django.utils import timezone

from accounts.deletion import excluir_conta
from accounts.models import Plan, Profile
from accounts.tasks import clear_expired_sessions
from accounts.tests import create_user
from mcp_server.models import AccessToken, AuthorizationCode, OAuthClient, ToolCall

from .base import CALLBACK, RESOURCE, ConectorTestCase


class DescobertaTest(ConectorTestCase):
    def test_metadados(self):
        for caminho in ("", "/mcp"):
            dados = self.client.get("/.well-known/oauth-protected-resource" + caminho).json()
            self.assertEqual(dados["resource"], RESOURCE)
            self.assertEqual(dados["authorization_servers"], ["http://testserver"])
        dados = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(dados["code_challenge_methods_supported"], ["S256"])
        self.assertEqual(dados["registration_endpoint"], "http://testserver/oauth/register")

    def test_sem_token_aponta_para_os_metadados(self):
        resposta = self.client.post("/mcp", "{}", content_type="application/json")
        self.assertEqual(resposta.status_code, 401)
        self.assertIn(
            'resource_metadata="http://testserver/.well-known/oauth-protected-resource/mcp"',
            resposta["WWW-Authenticate"],
        )

    @override_settings(MCP_PUBLIC_URL="https://smclab.com.br/")
    def test_endereco_fixo_vence_o_do_pedido(self):
        dados = self.client.get("/.well-known/oauth-protected-resource").json()
        self.assertEqual(dados["resource"], "https://smclab.com.br/mcp")


class RegistroTest(ConectorTestCase):
    def test_callbacks(self):
        casos = {
            "https://claude.com/api/mcp/auth_callback": 201,
            "https://chatgpt.com/connector_platform_oauth_redirect": 201,
            "https://chatgpt.com/connector/oauth/AbC123": 201,
            "http://localhost:6274/oauth/callback": 201,
            "https://evil.example/callback": 400,
            "https://claude.ai/outra-coisa": 400,
            "https://claude.ai.evil.example/api/mcp/auth_callback": 400,
            "http://evil.example/callback": 400,
            "https://chatgpt.com/connector/oauth/abc#frag": 400,
            "javascript:alert(1)": 400,
        }
        for uri, esperado in casos.items():
            with self.subTest(uri=uri):
                self.assertEqual(self.registrar(redirect_uris=[uri]).status_code, esperado)

    def test_segredo_so_em_hash(self):
        self.assertNotIn("client_secret", self.registrar().json())
        dados = self.registrar(token_endpoint_auth_method="client_secret_post").json()
        salvo = OAuthClient.objects.get(client_id=dados["client_id"])
        self.assertNotEqual(salvo.client_secret_hash, dados["client_secret"])

    @override_settings(RATELIMIT_ENABLE=True, MCP_REGISTRATIONS_PER_HOUR=2)
    def test_limite_por_ip(self):
        codigos = [self.registrar().status_code for _ in range(3)]
        self.assertEqual(codigos, [201, 201, 429])


class AutorizacaoTest(ConectorTestCase):
    def setUp(self):
        super().setUp()
        self.client_id = self.registrar().json()["client_id"]

    def abrir(self, **extra):
        self.client.force_login(self.user)
        return self.client.get("/oauth/authorize", self.parametros(self.client_id, **extra))

    def test_sem_login_vai_para_o_login_e_volta(self):
        resposta = self.client.get("/oauth/authorize", self.parametros(self.client_id))
        self.assertTrue(resposta["Location"].startswith("/accounts/login/?next=/oauth/authorize"))

    def test_consentimento_mostra_aplicativo_e_destino(self):
        resposta = self.abrir()
        self.assertContains(resposta, "Autorizar Claude")
        self.assertContains(resposta, "claude.ai")

    def test_nome_do_aplicativo_e_escapado(self):
        self.client_id = self.registrar(client_name="<script>x</script>").json()["client_id"]
        self.assertNotContains(self.abrir(), "<script>x</script>")

    def test_retorno_desconhecido_e_pagina_e_nao_redirect(self):
        self.assertEqual(self.abrir(redirect_uri="https://evil.example/cb").status_code, 400)

    def test_erros_que_voltam_para_o_cliente(self):
        self.assertIn("error=invalid_request", self.abrir(code_challenge="")["Location"])
        outro = self.abrir(resource="https://outro.example/mcp")
        self.assertIn("error=invalid_target", outro["Location"])

    def test_cancelar(self):
        self.client.force_login(self.user)
        resposta = self.client.post(
            "/oauth/authorize", {**self.parametros(self.client_id), "decision": "deny"}
        )
        self.assertIn("error=access_denied", resposta["Location"])
        self.assertFalse(AuthorizationCode.objects.exists())

    def test_so_premium_ou_superior(self):
        for plano, esperado in (
            (Plan.FREE, 403),
            (Plan.BASIC, 403),
            (Plan.PREMIUM, 200),
            (Plan.PREMIUM_PLUS, 200),
        ):
            with self.subTest(plano=plano):
                Profile.objects.update(plan=plano)
                self.user.refresh_from_db()
                self.assertEqual(self.abrir().status_code, esperado)

    def test_consentimento_exige_csrf(self):
        navegador = Client(enforce_csrf_checks=True)
        navegador.force_login(self.user)
        resposta = navegador.post(
            "/oauth/authorize", {**self.parametros(self.client_id), "decision": "allow"}
        )
        self.assertEqual(resposta.status_code, 403)


class TokenTest(ConectorTestCase):
    def test_codigo_vale_uma_vez_e_exige_o_verifier(self):
        cliente = self.registrar().json()["client_id"]
        codigo = self.codigo(cliente)
        self.assertEqual(self.trocar(cliente, codigo, verifier="x" * 64).status_code, 400)
        self.assertEqual(self.trocar(cliente, codigo).status_code, 200)
        self.assertEqual(self.trocar(cliente, codigo).json()["error"], "invalid_grant")

    def test_codigo_vencido_ou_de_outro_cliente(self):
        cliente, outro = (self.registrar().json()["client_id"] for _ in range(2))
        codigo = self.codigo(cliente)
        self.assertEqual(self.trocar(outro, codigo).status_code, 400)
        AuthorizationCode.objects.update(expires_at=timezone.now())
        self.assertEqual(self.trocar(cliente, codigo).status_code, 400)

    def test_cliente_confidencial_precisa_do_segredo(self):
        dados = self.registrar(token_endpoint_auth_method="client_secret_basic").json()
        codigo = self.codigo(dados["client_id"])
        self.assertEqual(self.trocar(dados["client_id"], codigo).status_code, 401)
        par = f"{dados['client_id']}:{dados['client_secret']}".encode()
        resposta = self.trocar(
            dados["client_id"],
            codigo,
            HTTP_AUTHORIZATION=f"Basic {base64.b64encode(par).decode()}",
        )
        self.assertEqual(resposta.status_code, 200)

    def test_refresh_gira_e_o_reuso_tardio_derruba_tudo(self):
        self.conectar()
        antigo = self.tokens["refresh_token"]
        novo = self.renovar(antigo).json()
        # Repetição imediata é rede ruim, não roubo.
        self.assertEqual(self.renovar(antigo).status_code, 400)
        self.assertEqual(self.rpc("ping", access=novo["access_token"]).status_code, 200)

        AccessToken.objects.filter(rotated_at__isnull=False).update(
            rotated_at=timezone.now() - timedelta(minutes=5)
        )
        self.assertEqual(self.renovar(antigo).status_code, 400)
        self.assertEqual(self.rpc("ping", access=novo["access_token"]).status_code, 401)

    def test_trocar_a_senha_derruba_a_conexao(self):
        self.conectar()
        self.assertEqual(self.rpc("ping").status_code, 200)
        self.user.set_password("OutraSenha456")
        self.user.save()
        self.assertEqual(self.rpc("ping").status_code, 401)
        self.assertEqual(self.renovar(self.tokens["refresh_token"]).status_code, 400)

    def test_token_vencido(self):
        self.conectar()
        AccessToken.objects.update(access_expires_at=timezone.now())
        resposta = self.rpc("ping")
        self.assertEqual(resposta.status_code, 401)
        self.assertIn('error="invalid_token"', resposta["WWW-Authenticate"])


class TransporteTest(ConectorTestCase):
    def setUp(self):
        super().setUp()
        self.conectar()

    def test_initialize_negocia_a_versao(self):
        for pedida, usada in (("2025-06-18", "2025-06-18"), ("2099-01-01", "2025-11-25")):
            resposta = self.rpc(
                "initialize", {"protocolVersion": pedida}, HTTP_MCP_PROTOCOL_VERSION=pedida
            )
            self.assertEqual(resposta.json()["result"]["protocolVersion"], usada)
        resposta = self.rpc("ping", HTTP_MCP_PROTOCOL_VERSION="2099-01-01")
        self.assertEqual(resposta.status_code, 400)

    def test_maquina_nao_manda_csrf(self):
        """O cliente de teste pula o CSRF; sem isto, um decorador fora do lugar só quebra no ar."""
        maquina = Client(enforce_csrf_checks=True)
        resposta = maquina.post(
            "/mcp",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.tokens['access_token']}",
        )
        self.assertEqual(resposta.status_code, 200)
        for caminho in ("/oauth/register", "/oauth/token"):
            self.assertNotEqual(maquina.post(caminho, {}).status_code, 403)

    def test_get_notificacao_json_ruim_e_metodo_desconhecido(self):
        self.assertEqual(self.client.get("/mcp").status_code, 405)
        auth = {"HTTP_AUTHORIZATION": f"Bearer {self.tokens['access_token']}"}
        aviso = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
        for corpo, esperado in ((aviso, 202), ("{", 400)):
            resposta = self.client.post("/mcp", corpo, content_type="application/json", **auth)
            self.assertEqual(resposta.status_code, esperado)
        self.assertEqual(self.rpc("nada").json()["error"]["code"], -32601)

    def test_pedidos_prontos(self):
        for pedido in self.rpc("prompts/list").json()["result"]["prompts"]:
            resposta = self.rpc("prompts/get", {"name": pedido["name"]}).json()["result"]
            self.assertTrue(resposta["messages"][0]["content"]["text"])
        self.assertIn("error", self.rpc("prompts/get", {"name": "x"}).json())


class ConexoesTest(ConectorTestCase):
    def test_desconectar_so_a_propria(self):
        self.conectar()
        familia = AccessToken.objects.get().family
        self.client.force_login(create_user(email="outro@test.com"))
        self.client.post("/conectar-ia/", {"family": familia})
        self.assertEqual(self.rpc("ping").status_code, 200)

        self.client.force_login(self.user)
        self.assertContains(self.client.get("/conectar-ia/"), "Desconectar")
        self.client.post("/conectar-ia/", {"family": familia})
        self.assertEqual(self.rpc("ping").status_code, 401)

    def test_pagina_para_assinante_e_para_free(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/conectar-ia/"), RESOURCE)
        Profile.objects.update(plan=Plan.FREE)
        resposta = self.client.get("/conectar-ia/")
        self.assertNotContains(resposta, RESOURCE)
        self.assertContains(resposta, "Seu plano ainda não inclui")

    def test_endereco_antigo_da_analise_leva_ao_conector(self):
        resposta = self.client.get("/trades/dashboard/avancado/analise-ia/")
        self.assertRedirects(resposta, "/conectar-ia/", fetch_redirect_response=False)

    def test_excluir_a_conta_apaga_conexoes_e_rastro(self):
        self.conectar()
        self.chamar("editar_operacao", id=1)
        self.assertTrue(ToolCall.objects.exists())
        excluir_conta(self.user)
        for modelo in (AccessToken, AuthorizationCode, ToolCall):
            self.assertFalse(modelo.objects.exists(), modelo)

    def test_limpeza_diaria(self):
        self.conectar()
        self.chamar("editar_operacao", id=1)
        antigo = timezone.now() - timedelta(days=91)
        clear_expired_sessions()
        self.assertEqual((AccessToken.objects.count(), ToolCall.objects.count()), (1, 1))
        ToolCall.objects.update(created_at=antigo)
        AccessToken.objects.update(refresh_expires_at=antigo)
        AuthorizationCode.objects.update(expires_at=antigo)
        clear_expired_sessions()
        for modelo in (AccessToken, AuthorizationCode, ToolCall):
            self.assertFalse(modelo.objects.exists(), modelo)

    def test_callback_registrado(self):
        self.conectar()
        self.assertEqual(OAuthClient.objects.get().redirect_uris, [CALLBACK])
