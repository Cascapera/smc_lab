"""
URL configuration for trader_portal project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

from django.conf import settings
from django.conf.urls.static import static
from django.templatetags.static import static as static_url
from django.urls import include, path
from django.views.generic import RedirectView, TemplateView

from trader_portal.admin_site import admin_site
from trader_portal.health import healthz
from trades.views import MuralView

urlpatterns = [
    # Saúde do sistema para monitor externo. Sem autenticação de propósito: quem
    # consulta é um serviço de fora, e o corpo não expõe nada além de "está
    # fresco ou não".
    path("healthz", healthz, name="healthz"),
    path(
        "favicon.ico",
        RedirectView.as_view(url=static_url("image/fav.png"), permanent=True),
    ),
    path("admin/", admin_site.urls),
    path("accounts/", include("accounts.urls")),
    path("pagamentos/", include("payments.urls", namespace="payments")),
    path("discord/", include("discord_integration.urls", namespace="discord")),
    path("trades/", include("trades.urls")),
    path("api/v1/", include("api.urls")),
    path("", include("mcp_server.urls")),
    path("macro/", include("macro.urls", namespace="macro")),
    path(
        "recursos/",
        TemplateView.as_view(template_name="recursos.html"),
        name="recursos",
    ),
    path("mural/", MuralView.as_view(), name="mural"),
    path("termos/", TemplateView.as_view(template_name="termos.html"), name="termos"),
    path(
        "privacidade/",
        TemplateView.as_view(template_name="privacidade.html"),
        name="privacidade",
    ),
    path(
        "",
        TemplateView.as_view(template_name="landing.html"),
        name="landing",
    ),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    try:
        import debug_toolbar

        urlpatterns = [
            path("__debug__/", include(debug_toolbar.urls)),
        ] + urlpatterns
    except ImportError:
        pass
