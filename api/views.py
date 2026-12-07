"""Endpoints usados pelo app de celular. Autenticação só por token (JWT)."""

from __future__ import annotations

import logging
import mimetypes
from decimal import Decimal

from django.contrib.auth import authenticate
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import (
    APIException,
    PermissionDenied,
    ValidationError,
)
from rest_framework.generics import RetrieveUpdateAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenRefreshView

from accounts.deletion import AssinaturaNaoCancelada, excluir_conta
from accounts.forms import UserRegistrationForm
from accounts.models import Plan
from macro.models import MacroScore, MacroVariation
from macro.views import ATIVOS_VISIVEIS, rotulo_visivel, score_como_dict
from payments.services.stores import get_store_user_id, store_status, sync_store_subscription
from trades.analytics import (
    _aggregate_by,
    compute_advanced_metrics,
    compute_drawdown_series,
    compute_user_dashboard,
)
from trades.models import (
    HighTimeFrame,
    RegionHTF,
    ResultType,
    SMCPanel,
    Trade,
    Trend,
    Trigger,
)

from .models import DeviceToken
from .permissions import PlanoBasico
from .ratelimit import limitar
from .serializers import (
    DeleteAccountSerializer,
    DeviceSerializer,
    LoginSerializer,
    LogoutSerializer,
    MeSerializer,
    RefreshSerializer,
    RegisterSerializer,
    TradeSerializer,
)

logger = logging.getLogger(__name__)


class ServicoIndisponivel(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE


def _validar(serializer_class, request) -> dict:
    serializer = serializer_class(data=request.data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _sessao(user) -> dict:
    """
    Tokens e perfil de quem acabou de entrar.

    De propósito, não dispara `user_logged_in` nem mexe em `last_login`: o site
    derruba a sessão do navegador nos dois casos.
    """
    refresh = RefreshToken.for_user(user)
    return {
        "access": str(refresh.access_token),
        "refresh": str(refresh),
        "user": MeSerializer(user).data,
    }


# --------------------------------------------------------------------------------------
# Conta
# --------------------------------------------------------------------------------------


class LoginView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)

    def post(self, request):
        limitar(request, "login", "5/m")
        dados = _validar(LoginSerializer, request)
        user = authenticate(
            request, username=dados["email"].strip().lower(), password=dados["password"]
        )
        if user is None:
            raise ValidationError({"detail": "E-mail ou senha incorretos."})
        return Response(_sessao(user))


class RefreshView(TokenRefreshView):
    serializer_class = RefreshSerializer


class RegisterView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)

    def post(self, request):
        limitar(request, "cadastro", "3/m")
        dados = _validar(RegisterSerializer, request)
        form = UserRegistrationForm(
            {
                "email": dados["email"],
                "first_name": dados["first_name"],
                "last_name": dados["last_name"],
                "password1": dados["password"],
                "password2": dados["password"],
            }
        )
        if not form.is_valid():
            # O app tem um campo de senha só; o form separa em dois.
            erros: dict[str, list[str]] = {}
            for campo, mensagens in form.errors.items():
                nome = "password" if campo.startswith("password") else campo
                erros.setdefault(nome, []).extend(mensagens)
            raise ValidationError(erros)

        try:
            with transaction.atomic():
                user = form.save()
        except IntegrityError as exc:
            # Dois cadastros simultâneos com o mesmo e-mail.
            raise ValidationError(
                {"email": ["Já existe uma conta cadastrada com este e-mail."]}
            ) from exc

        profile = user.profile
        profile.terms_accepted = profile.privacy_accepted = True
        profile.terms_accepted_at = profile.privacy_accepted_at = timezone.now()
        profile.save()
        return Response(_sessao(user), status=status.HTTP_201_CREATED)


class LogoutView(APIView):
    def post(self, request):
        dados = _validar(LogoutSerializer, request)
        try:
            RefreshToken(dados["refresh"]).blacklist()
        except TokenError:
            pass  # vencido ou já encerrado: o resultado é o mesmo
        if token := dados.get("expo_push_token"):
            request.user.device_tokens.filter(expo_push_token=token).update(active=False)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(RetrieveUpdateAPIView):
    serializer_class = MeSerializer
    http_method_names = ("get", "patch", "head", "options")

    def get_object(self):
        return self.request.user


class DeleteAccountView(APIView):
    """Exclusão da conta pelo app, exigida pela App Store e pelo Google Play."""

    def post(self, request):
        limitar(request, "excluir-conta", "5/m", key="user")
        dados = _validar(DeleteAccountSerializer, request)
        if request.user.is_staff or request.user.is_superuser:
            raise PermissionDenied("Contas da equipe só são removidas pelo admin.")
        if not request.user.check_password(dados["password"]):
            raise ValidationError({"password": ["Senha incorreta."]})
        try:
            excluir_conta(request.user)
        except AssinaturaNaoCancelada as exc:
            raise ServicoIndisponivel(
                "Não foi possível cancelar sua assinatura agora, então a conta não foi "
                "excluída. Tente novamente em alguns minutos."
            ) from exc
        return Response(status=status.HTTP_204_NO_CONTENT)


class SubscriptionView(APIView):
    """Assinatura pelas lojas. O app chama o POST logo depois de uma compra."""

    def get(self, request):
        return Response(store_status(request.user.profile))

    def post(self, request):
        limitar(request, "assinatura", "20/m")
        profile = request.user.profile
        get_store_user_id(profile)
        try:
            sync_store_subscription(profile.pk)
        except Exception as exc:
            logger.exception("[api] Falha ao conferir a compra de user_id=%s", request.user.pk)
            raise ServicoIndisponivel(
                "Sua compra foi feita, mas ainda não conseguimos liberar o plano. "
                "Isso acontece sozinho em alguns minutos."
            ) from exc
        profile.refresh_from_db()
        return Response(store_status(profile))


class DeviceView(APIView):
    def post(self, request):
        dados = _validar(DeviceSerializer, request)
        DeviceToken.objects.update_or_create(
            expo_push_token=dados["expo_push_token"],
            defaults={"user": request.user, "platform": dados["platform"], "active": True},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


# --------------------------------------------------------------------------------------
# Trades
# --------------------------------------------------------------------------------------


def _trades_vigentes(user):
    """Trades depois do último zeramento da conta, como no painel do site."""
    trades = Trade.objects.filter(user=user)
    if user.profile.last_reset_at:
        trades = trades.filter(executed_at__gte=user.profile.last_reset_at)
    return trades


class TradeViewSet(ModelViewSet):
    serializer_class = TradeSerializer
    http_method_names = ("get", "post", "patch", "delete", "head", "options")
    lookup_value_regex = r"\d+"

    def get_queryset(self):
        if self.action != "list":
            return Trade.objects.filter(user=self.request.user)

        trades = _trades_vigentes(self.request.user)
        params = self.request.query_params
        if simbolo := params.get("symbol"):
            trades = trades.filter(symbol__icontains=simbolo)
        if resultado := params.get("result_type"):
            trades = trades.filter(result_type=resultado)
        if params.get("incomplete") == "true":
            trades = trades.filter(is_complete=False)
        return trades

    def perform_create(self, serializer) -> None:
        serializer.save(user=self.request.user)

    @action(detail=False, url_path="choices")
    def field_choices(self, request):
        """Opções de cada campo de escolha, para o app não manter uma cópia."""
        return Response(
            {
                campo.name: [{"value": valor, "label": rotulo} for valor, rotulo in campo.choices]
                for campo in Trade._meta.fields
                if campo.choices
            }
        )

    @action(detail=True)
    def screenshot(self, request, pk=None):
        trade = self.get_object()
        if not trade.screenshot:
            raise Http404
        try:
            arquivo = trade.screenshot.open("rb")
        except OSError as exc:
            raise Http404 from exc
        tipo, _ = mimetypes.guess_type(trade.screenshot.name)
        return FileResponse(arquivo, content_type=tipo or "image/jpeg")


class SummaryView(APIView):
    def get(self, request):
        painel = compute_user_dashboard(request.user)
        trades = _trades_vigentes(request.user)
        inicio_do_mes = timezone.localtime().replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        mes = trades.filter(executed_at__gte=inicio_do_mes).aggregate(
            total_trades=Count("id"),
            wins=Count("id", filter=Q(result_type=ResultType.GAIN)),
            total_profit=Coalesce(Sum("profit_amount"), Decimal("0")),
        )
        total = mes["total_trades"]
        return Response(
            {
                "summary": painel["summary"],
                "month": {
                    "total_trades": total,
                    "total_profit": float(mes["total_profit"]),
                    "win_rate": round(mes["wins"] / total * 100, 2) if total else 0.0,
                },
                "incomplete_trades": trades.filter(is_complete=False).count(),
                "balance_series": painel["balance_series"],
            }
        )


# --------------------------------------------------------------------------------------
# Painel macro
# --------------------------------------------------------------------------------------


def _linhas(tabela: list[dict]) -> list[dict]:
    """Linhas de `_aggregate_by` com números em float, como o app espera."""
    return [{**linha, "avg_profit": float(linha["avg_profit"])} for linha in tabela]


def _ou_nulo(valor):
    """As métricas do site usam "N/D" quando não há como calcular; o app recebe null."""
    return None if valor == "N/D" else float(valor)


class DashboardView(APIView):
    """
    O Dashboard do site. O resumo vale para todos os planos; a parte avançada
    só vai para Premium e Premium+, como o Dashboard Avançado do site. Para os
    outros, `advanced` vem nulo: nada do avançado é calculado nem enviado.
    """

    def get(self, request):
        painel = compute_user_dashboard(request.user)
        resumo = painel["summary"]
        dados = {
            "summary": resumo,
            "balance_series": painel["balance_series"],
            "result_distribution": painel["result_distribution"],
            "by_market": _linhas(painel["by_market"]),
            "advanced": None,
        }
        if not request.user.profile.has_plan_at_least(Plan.PREMIUM):
            return Response(dados)

        trades = _trades_vigentes(request.user).order_by("executed_at")
        serie = painel["balance_series"]
        metricas = compute_advanced_metrics(trades, serie, resumo["initial_balance"], resumo)
        drawdown, _, _ = compute_drawdown_series(serie, resumo["initial_balance"])
        tabelas = [
            ("Por setup", painel["by_setup"]),
            ("Por tipo de entrada", painel["by_entry_type"]),
            (
                "Por contexto macro (HTF)",
                _aggregate_by(trades, "high_time_frame", dict(HighTimeFrame.choices)),
            ),
            ("Por tendência", _aggregate_by(trades, "trend", dict(Trend.choices))),
            ("Por Painel SMC", _aggregate_by(trades, "smc_panel", dict(SMCPanel.choices))),
            ("Por região HTF", _aggregate_by(trades, "region_htf", dict(RegionHTF.choices))),
            ("Por gatilho", _aggregate_by(trades, "trigger", dict(Trigger.choices))),
        ]
        dados["advanced"] = {
            "profit_factor": _ou_nulo(metricas["profit_factor"]),
            "payoff": _ou_nulo(metricas["payoff"]),
            "max_drawdown": metricas["max_drawdown"],
            "max_drawdown_pct": metricas["max_drawdown_pct"],
            "longest_win_streak": metricas["longest_win_streak"],
            "longest_loss_streak": metricas["longest_loss_streak"],
            "drawdown_series": drawdown,
            "tables": [{"title": titulo, "rows": _linhas(linhas)} for titulo, linhas in tabelas],
        }
        return Response(dados)


class MacroView(APIView):
    """Últimas pontuações do painel e a variação dos ativos visíveis."""

    permission_classes = (IsAuthenticated, PlanoBasico)

    def get(self, request):
        pontuacoes = MacroScore.objects.order_by("-measurement_time")[:40]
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
        return Response(
            {
                "scores": [score_como_dict(s) for s in pontuacoes],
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
        )
