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
from macro.models import MacroScore, MacroVariation
from macro.views import ATIVOS_VISIVEIS, rotulo_visivel, score_como_dict
from payments.services.stores import get_store_user_id, store_status, sync_store_subscription
from trades.analytics import compute_user_dashboard
from trades.models import ResultType, Trade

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
