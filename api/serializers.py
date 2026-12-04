from __future__ import annotations

from django.contrib.auth import get_user_model
from django.utils.crypto import constant_time_compare
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.reverse import reverse
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings as jwt_settings
from rest_framework_simplejwt.utils import get_md5_hash_password

from trades.models import Trade

from .models import Platform

User = get_user_model()


class LoginSerializer(serializers.Serializer):
    email = serializers.CharField()
    password = serializers.CharField(trim_whitespace=False)


class RefreshSerializer(TokenRefreshSerializer):
    """
    Renovação que recusa usuário apagado e senha trocada.

    A do simplejwt responde 500 no primeiro caso e, no segundo, entrega um token
    de acesso que nenhum endpoint aceita.
    """

    def validate(self, attrs):
        token = self.token_class(attrs["refresh"])
        user = User.objects.filter(pk=token.get(jwt_settings.USER_ID_CLAIM)).first()
        if user is None or not constant_time_compare(
            token.get(jwt_settings.REVOKE_TOKEN_CLAIM) or "",
            get_md5_hash_password(user.password),
        ):
            raise AuthenticationFailed("Sessão encerrada. Entre novamente.")
        return super().validate(attrs)


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField()
    expo_push_token = serializers.CharField(required=False)


class RegisterSerializer(serializers.Serializer):
    """Só o formato; as regras de e-mail e senha são as do formulário do site."""

    email = serializers.CharField()
    password = serializers.CharField(trim_whitespace=False)
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150, required=False, default="", allow_blank=True)
    terms_accepted = serializers.BooleanField()
    privacy_accepted = serializers.BooleanField()

    def validate_terms_accepted(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError("É preciso aceitar os termos de uso.")
        return value

    def validate_privacy_accepted(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError("É preciso aceitar a política de privacidade.")
        return value


class MeSerializer(serializers.ModelSerializer):
    plan = serializers.CharField(source="profile.active_plan", read_only=True)
    plan_label = serializers.CharField(source="profile.get_active_plan_display", read_only=True)
    plan_expires_at = serializers.DateTimeField(source="profile.plan_expires_at", read_only=True)

    class Meta:
        model = User
        fields = (
            "id",
            "email",
            "first_name",
            "last_name",
            "plan",
            "plan_label",
            "plan_expires_at",
        )
        read_only_fields = ("id", "email")


class DeleteAccountSerializer(serializers.Serializer):
    password = serializers.CharField(trim_whitespace=False)


class DeviceSerializer(serializers.Serializer):
    expo_push_token = serializers.RegexField(
        r"^Expo(nent)?PushToken\[[^\]]+\]$",
        max_length=200,
        error_messages={"invalid": "Token do Expo inválido."},
    )
    platform = serializers.ChoiceField(choices=Platform.choices)


class TradeSerializer(serializers.ModelSerializer):
    missing_details = serializers.ListField(child=serializers.CharField(), read_only=True)
    screenshot_url = serializers.SerializerMethodField()

    class Meta:
        model = Trade
        fields = (
            "id",
            "executed_at",
            "symbol",
            "market",
            "direction",
            "quantity",
            "result_type",
            "currency",
            "profit_amount",
            *Trade.DETAIL_FIELDS,
            "is_public",
            "display_as_anonymous",
            "screenshot",
            "screenshot_url",
            "notes",
            "is_complete",
            "missing_details",
            "created_at",
        )
        # Nunca devolve o caminho em /media/, que não é servido em produção.
        extra_kwargs = {"screenshot": {"write_only": True}}

    def get_screenshot_url(self, trade: Trade) -> str | None:
        if not trade.screenshot:
            return None
        return reverse("api:trade-screenshot", args=[trade.pk], request=self.context.get("request"))

    def validate_symbol(self, value: str) -> str:
        return value.strip().upper()

    def validate(self, attrs):
        if self.instance is None:
            # O padrão do modelo é "Neutro": sem isto, quem não informou o painel
            # teria uma resposta inventada nos relatórios.
            attrs.setdefault("smc_panel", "")
            # Em multipart, o DRF lê booleano ausente como False, o que tiraria o
            # anonimato de quem não pediu.
            if "display_as_anonymous" not in self.initial_data:
                attrs["display_as_anonymous"] = True

        publico = attrs.get("is_public", getattr(self.instance, "is_public", False))
        if not publico:
            attrs["display_as_anonymous"] = True
        return attrs
