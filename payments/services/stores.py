"""
Assinaturas compradas no app, pelo Google Play ou pela App Store.

O RevenueCat recebe as compras das duas lojas. O aviso dele (webhook) só diz que
algo mudou: o plano sai sempre da consulta à API, então aviso repetido, atrasado
ou fora de ordem não tem efeito.

No RevenueCat, o identificador de cada entitlement é o valor do plano: `basic`,
`premium` e `premium_plus`.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.models import PLAN_RANK, Plan, Profile

from ..models import Store, Subscription, SubscriptionStatus
from .plans import _schedule_discord_sync, dias_de_carencia

logger = logging.getLogger(__name__)

# Fora desta lista ficam a loja de teste do RevenueCat, em que qualquer um
# "compra" de graça, e as demais lojas que não usamos.
LOJAS = {"play_store": Store.GOOGLE, "app_store": Store.APPLE}


def fetch_subscriber(app_user_id: str) -> dict:
    if not settings.REVENUECAT_SECRET_KEY:
        raise RuntimeError("REVENUECAT_SECRET_KEY não configurada.")
    resp = requests.get(
        f"https://api.revenuecat.com/v1/subscribers/{app_user_id}",
        headers={"Authorization": f"Bearer {settings.REVENUECAT_SECRET_KEY}"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["subscriber"]


def get_store_user_id(profile: Profile) -> str:
    """Código do aluno nas lojas. Aleatório: quem o conhece consulta a assinatura."""
    if profile.store_user_id is None:
        Profile.objects.filter(pk=profile.pk, store_user_id=None).update(store_user_id=uuid.uuid4())
        profile.refresh_from_db(fields=["store_user_id"])
    return str(profile.store_user_id)


def _assinatura_da_loja(profile: Profile) -> Subscription | None:
    return (
        Subscription.objects.filter(user_id=profile.user_id)
        .exclude(store=Store.MERCADOPAGO)
        .first()
    )


def _plano_veio_da_loja(profile: Profile, assinatura: Subscription | None) -> bool:
    """
    O perfil guarda um plano só. Ele é da loja enquanto tiver exatamente o plano e
    a validade que a loja gravou; qualquer outro evento ou ajuste manual muda isso.
    """
    return bool(
        assinatura
        and assinatura.access_until
        and profile.plan == assinatura.plan
        and profile.plan_expires_at == assinatura.access_until
    )


def store_status(profile: Profile) -> dict:
    """De onde vem o plano atual e se o aluno pode comprar pelo app."""
    assinatura = _assinatura_da_loja(profile)
    da_loja = _plano_veio_da_loja(profile, assinatura)
    return {
        "app_user_id": get_store_user_id(profile),
        "store": assinatura.store if da_loja else None,
        # Quem já paga pelo site pagaria duas vezes.
        "can_purchase": da_loja or profile.active_plan() == Plan.FREE,
    }


def _melhor_compra(subscriber: dict) -> tuple[str, str, datetime, dict] | None:
    """Plano mais alto em vigor: (plano, loja, fim do acesso, dados da compra)."""
    melhor = None
    for plano, direito in (subscriber.get("entitlements") or {}).items():
        compra = (subscriber.get("subscriptions") or {}).get(direito.get("product_identifier"), {})
        loja = LOJAS.get(compra.get("store"))
        fim = direito.get("grace_period_expires_date") or direito.get("expires_date")
        if plano not in PLAN_RANK or loja is None or compra.get("refunded_at") or not fim:
            continue
        fim = parse_datetime(fim)
        if fim <= timezone.now():
            continue
        if melhor is None or PLAN_RANK[plano] > PLAN_RANK[melhor[0]]:
            melhor = (plano, loja, fim, compra)
    return melhor


@transaction.atomic
def sync_store_subscription(profile_id: int) -> None:
    """Deixa o plano do aluno igual ao que as lojas dizem."""
    # A consulta é feita com a linha travada: assim uma resposta antiga não é
    # gravada por cima de uma mais nova.
    profile = Profile.objects.select_for_update().get(pk=profile_id)
    melhor = _melhor_compra(fetch_subscriber(str(profile.store_user_id)))
    assinatura = _assinatura_da_loja(profile)
    da_loja = _plano_veio_da_loja(profile, assinatura)

    if melhor is None:
        if assinatura:
            assinatura.status = SubscriptionStatus.EXPIRED
            assinatura.access_until = None
            assinatura.save(update_fields=["status", "access_until", "updated_at"])
        if da_loja:
            _gravar_plano(profile, Plan.FREE, None)
        return

    plano, loja, fim, compra = melhor
    # A folga cobre o atraso do aviso de renovação. Se a assinatura acabar mesmo,
    # o aviso de fim tira o acesso sem esperar por ela.
    acesso_ate = fim + timedelta(days=dias_de_carencia())
    assinatura = assinatura or Subscription(user_id=profile.user_id)
    assinatura.store = loja
    assinatura.plan = plano
    # Prefixo para o webhook do Mercado Pago, que procura por `plan_key`, não
    # confundir esta assinatura com uma dele.
    assinatura.plan_key = f"{loja}:{plano}"
    assinatura.status = SubscriptionStatus.AUTHORIZED
    assinatura.next_payment_date = fim
    assinatura.access_until = acesso_ate
    assinatura.raw_payload = compra
    assinatura.save()

    vigente = profile.active_plan()
    if da_loja or PLAN_RANK[plano] > PLAN_RANK[vigente]:
        _gravar_plano(profile, plano, acesso_ate)
    elif plano == vigente:
        # Sem validade é acesso permanente: não encurta.
        if profile.plan_expires_at and profile.plan_expires_at < acesso_ate:
            _gravar_plano(profile, plano, acesso_ate)
    else:
        logger.warning(
            "[payments] Compra de %s na loja ignorada para user_id=%s, que tem %s vigente. "
            "Verifique se há cobrança duplicada.",
            plano,
            profile.user_id,
            vigente,
        )


def _gravar_plano(profile: Profile, plano: str, ate: datetime | None) -> None:
    if (profile.plan, profile.plan_expires_at) == (plano, ate):
        return
    profile.plan = plano
    profile.plan_expires_at = ate
    profile.save(update_fields=["plan", "plan_expires_at"])
    _schedule_discord_sync(profile.user_id)
    logger.info("[payments] Plano %s pela loja para user_id=%s", plano, profile.user_id)


def profiles_do_evento(evento: dict) -> list[int]:
    """Perfis citados no aviso. Numa transferência, são os dois lados."""
    ids = [evento.get("app_user_id"), evento.get("original_app_user_id")]
    for campo in ("aliases", "transferred_from", "transferred_to"):
        ids += evento.get(campo) or []
    codigos = set()
    for valor in ids:
        try:
            codigos.add(uuid.UUID(str(valor)))
        except ValueError:
            continue  # id anônimo do RevenueCat
    return list(Profile.objects.filter(store_user_id__in=codigos).values_list("pk", flat=True))
