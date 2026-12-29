"""
Exclusão de conta pedida pelo próprio usuário.

Apaga os dados pessoais e os trades, mas mantém a linha do usuário anonimizada:
`Payment` e `Subscription` apontam para ela com CASCADE, e apagar o usuário
levaria junto o histórico financeiro (reembolso, contestação, fisco).
"""

from __future__ import annotations

import logging

import requests
from django.db import transaction
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from payments.models import SubscriptionStatus
from payments.services.mercadopago import cancel_preapproval, fetch_preapproval

from .models import Profile, User

logger = logging.getLogger(__name__)


class AssinaturaNaoCancelada(Exception):
    """O Mercado Pago não confirmou o cancelamento; a conta não pode sair."""


def _cancelar_assinaturas(user: User) -> None:
    """
    Sem isto o cartão continuaria sendo cobrado por uma conta que não existe.

    O status é lido do Mercado Pago e não do banco: um webhook perdido deixa
    como pendente aqui uma assinatura que lá já está cobrando.
    """
    assinaturas = user.subscriptions.exclude(mp_preapproval_id="").exclude(
        status=SubscriptionStatus.CANCELLED
    )
    for preapproval_id in set(assinaturas.values_list("mp_preapproval_id", flat=True)):
        try:
            situacao = fetch_preapproval(preapproval_id).get("status")
            if situacao in {"cancelled", "canceled", "expired"}:
                continue
            cancel_preapproval(preapproval_id)
        except Exception as exc:
            resposta = exc.response if isinstance(exc, requests.HTTPError) else None
            if resposta is not None and resposta.status_code == 404:
                continue
            logger.exception(
                "[accounts] Exclusão da conta user_id=%s parada: assinatura %s não cancelada.",
                user.pk,
                preapproval_id,
            )
            raise AssinaturaNaoCancelada(preapproval_id) from exc


def _remover_cargos_do_discord(discord_user_id: str) -> None:
    from discord_integration.tasks import remove_roles

    try:
        remove_roles.delay(discord_user_id)
    except Exception as exc:
        logger.error("[accounts] Falha ao enfileirar remoção de cargos: %s", exc, exc_info=True)


def excluir_conta(user: User) -> None:
    _cancelar_assinaturas(user)

    with transaction.atomic():
        discord_user_id = user.profile.discord_user_id

        user.trades.all().delete()
        user.ai_analytics_runs.all().delete()
        user.device_tokens.all().delete()
        user.mcp_tokens.all().delete()
        user.mcp_codes.all().delete()
        user.mcp_calls.all().delete()
        OutstandingToken.objects.filter(user=user).delete()

        # Perfil novo em branco: webhooks atrasados do Mercado Pago ainda
        # procuram o perfil deste usuário.
        Profile.objects.filter(user=user).delete()
        Profile.objects.create(user=user, email_opt_in=False)

        user.username = user.email = f"conta-excluida-{user.pk}@invalid.local"
        user.first_name = user.last_name = ""
        user.is_active = False
        user.set_unusable_password()
        user.save()

        if discord_user_id:
            transaction.on_commit(lambda: _remover_cargos_do_discord(discord_user_id))

    logger.info("[accounts] Conta excluída a pedido do usuário: user_id=%s", user.pk)
