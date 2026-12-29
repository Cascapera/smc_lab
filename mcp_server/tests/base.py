import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

from django.core.cache import cache
from django.test import TestCase

from accounts.models import Plan
from accounts.tests import create_profile, create_user
from mcp_server.models import Promocao

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
RESOURCE = "http://testserver/mcp"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


class ConectorTestCase(TestCase):
    """Conecta como o Claude: registro, consentimento, token e chamadas em /mcp."""

    def setUp(self):
        cache.clear()
        self.user = create_user()
        create_profile(self.user, plan=Plan.PREMIUM)
        # A migração cria a promoção de janeiro de 2027: aqui cada teste define a sua.
        Promocao.objects.all().delete()

    def registrar(self, **extra):
        corpo = {"redirect_uris": [CALLBACK], "client_name": "Claude", **extra}
        return self.client.post(
            "/oauth/register", json.dumps(corpo), content_type="application/json"
        )

    def parametros(self, client_id, **extra):
        return {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "state": "xyz",
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "resource": RESOURCE,
            **extra,
        }

    def codigo(self, client_id):
        self.client.force_login(self.user)
        resposta = self.client.post(
            "/oauth/authorize", {**self.parametros(client_id), "decision": "allow"}
        )
        self.assertEqual(resposta.status_code, 302, resposta.content[:300])
        query = parse_qs(urlsplit(resposta["Location"]).query)
        self.assertEqual((query["state"], query["iss"]), (["xyz"], ["http://testserver"]))
        return query["code"][0]

    def trocar(self, client_id, codigo, verifier=VERIFIER, **extra):
        return self.client.post(
            "/oauth/token",
            {
                "grant_type": "authorization_code",
                "code": codigo,
                "redirect_uri": CALLBACK,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": RESOURCE,
            },
            **extra,
        )

    def conectar(self):
        self.client_id = self.registrar().json()["client_id"]
        self.tokens = self.trocar(self.client_id, self.codigo(self.client_id)).json()
        self.client.logout()
        return self.tokens["access_token"]

    def renovar(self, refresh):
        return self.client.post(
            "/oauth/token",
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": self.client_id,
            },
        )

    def rpc(self, method, params=None, access=None, **headers):
        return self.client.post(
            "/mcp",
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {access or self.tokens['access_token']}",
            **headers,
        )

    def chamar(self, ferramenta, **argumentos):
        """Devolve o resultado; erro da ferramenta vira texto."""
        resposta = self.rpc("tools/call", {"name": ferramenta, "arguments": argumentos})
        self.assertEqual(resposta.status_code, 200, resposta.content[:300])
        resultado = resposta.json()["result"]
        texto = resultado["content"][0]["text"]
        return texto if resultado["isError"] else json.loads(texto)
