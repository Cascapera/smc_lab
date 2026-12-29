"""Resposta para falha de CSRF. A proteção não muda: o POST recusado continua recusado."""

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render, resolve_url
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.csrf import csrf_failure as csrf_failure_padrao

from .forms import EmailAuthenticationForm


def csrf_failure(request, reason=""):
    """
    No login, troca a tela de "Proibido" por algo útil.

    O caso comum é o toque duplo em "Entrar": o primeiro envio loga e troca o token, e
    o segundo chega com o token antigo. Quem já entrou segue para onde ia.
    """
    if request.path != reverse("accounts:login"):
        return csrf_failure_padrao(request, reason=reason)

    email = request.POST.get("username", "").strip().lower()
    if request.user.is_authenticated and request.user.get_username().lower() == email:
        destino = request.GET.get("next", "")
        if not url_has_allowed_host_and_scheme(
            destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            destino = resolve_url(settings.LOGIN_REDIRECT_URL)
        return redirect(destino)

    messages.warning(request, "A página de login expirou. Entre de novo, por favor.")
    form = EmailAuthenticationForm(request, initial={"username": email})
    return render(request, "accounts/login.html", {"form": form}, status=403)
