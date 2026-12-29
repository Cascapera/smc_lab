"""Quem pode usar o conector: Premium ou superior e, durante uma promoção, também o Basic."""

from django.db.models import Q
from django.utils import timezone

from accounts.models import Plan

from .models import Promocao


def promocao_ativa() -> bool:
    agora = timezone.now()
    return (
        Promocao.objects.filter(inicio__lte=agora)
        .filter(Q(fim__isnull=True) | Q(fim__gt=agora))
        .exists()
    )


def tem_acesso(user) -> bool:
    """Consultado a cada chamada: o plano pode vencer e a promoção, acabar."""
    profile = getattr(user, "profile", None)
    if profile is None or not profile.has_plan_at_least(Plan.BASIC):
        return False
    return profile.has_plan_at_least(Plan.PREMIUM) or promocao_ativa()


def planos_com_acesso() -> str:
    return "Basic, Premium e Premium+" if promocao_ativa() else "Premium e Premium+"
