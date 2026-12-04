from __future__ import annotations

from django_ratelimit.core import is_ratelimited
from rest_framework.exceptions import Throttled

from accounts.ratelimit import client_ip_key


def limitar(request, grupo: str, taxa: str, key=client_ip_key) -> None:
    """Rate limit por IP real do cliente, com as mesmas regras do site."""
    if is_ratelimited(request, group=f"api:{grupo}", key=key, rate=taxa, increment=True):
        raise Throttled(detail="Muitas tentativas. Aguarde alguns minutos e tente de novo.")
