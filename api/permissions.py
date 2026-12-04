from __future__ import annotations

from rest_framework.permissions import BasePermission

from accounts.models import Plan


class PlanoBasico(BasePermission):
    """Mesma regra do `plan_required_api(Plan.BASIC)` usado no site."""

    message = "Recurso disponível apenas para assinantes."

    def has_permission(self, request, view) -> bool:
        profile = getattr(request.user, "profile", None)
        return profile is not None and profile.has_plan_at_least(Plan.BASIC)
