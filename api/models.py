from __future__ import annotations

from django.conf import settings
from django.db import models


class Platform(models.TextChoices):
    ANDROID = "android", "Android"
    IOS = "ios", "iOS"


class DeviceToken(models.Model):
    """Aparelho que recebe notificações push, pelo serviço do Expo."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="device_tokens",
    )
    # Único: o token é do aparelho. Se outro aluno entrar no mesmo celular, o
    # token muda de dono em vez de receber os avisos dos dois.
    expo_push_token = models.CharField("token do Expo", max_length=200, unique=True)
    platform = models.CharField("plataforma", max_length=10, choices=Platform.choices)
    active = models.BooleanField("ativo", default=True)
    created_at = models.DateTimeField("criado em", auto_now_add=True)
    updated_at = models.DateTimeField("atualizado em", auto_now=True)

    class Meta:
        verbose_name = "aparelho"
        verbose_name_plural = "aparelhos"

    def __str__(self) -> str:
        return f"{self.get_platform_display()} de {self.user}"
