"""Apaga o que o conector deixa para trás. Chamado pela limpeza diária de `accounts.tasks`."""

from datetime import timedelta

from django.utils import timezone

from .models import AccessToken, AuthorizationCode, ToolCall

# O rastro guarda o que a IA mandou gravar, com valores e anotações do assinante: fica o
# tempo de investigar um problema, não para sempre.
DIAS_DO_RASTRO = 90


def limpar_vencidos() -> None:
    agora = timezone.now()
    AuthorizationCode.objects.filter(expires_at__lt=agora).delete()
    # O par girado fica até o refresh vencer: é ele que denuncia o reuso de um token copiado.
    AccessToken.objects.filter(refresh_expires_at__lt=agora).delete()
    ToolCall.objects.filter(created_at__lt=agora - timedelta(days=DIAS_DO_RASTRO)).delete()
