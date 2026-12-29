from django.urls import path
from django.views.generic import RedirectView

from .views import (
    AdvancedDashboardView,
    DashboardView,
    GlobalAnalyticsIAView,
    GlobalDashboardView,
    StatisticsView,
    TradeCreateView,
    TradeDeleteView,
    TradeScreenshotView,
    TradeUpdateView,
)

app_name = "trades"

urlpatterns = [
    path("dashboard/", DashboardView.as_view(), name="dashboard"),
    path("dashboard/avancado/", AdvancedDashboardView.as_view(), name="dashboard_advanced"),
    path("dashboard/avancado/estatisticas/", StatisticsView.as_view(), name="statistics"),
    # Endereço antigo da análise por GPT, que virou o conector.
    path("dashboard/avancado/analise-ia/", RedirectView.as_view(pattern_name="mcp_connections")),
    path("dashboard/global/", GlobalDashboardView.as_view(), name="dashboard_global"),
    path(
        "dashboard/global/analise-ia/", GlobalAnalyticsIAView.as_view(), name="analytics_ia_global"
    ),
    path("nova/", TradeCreateView.as_view(), name="trade_add"),
    path("editar/<int:pk>/", TradeUpdateView.as_view(), name="trade_edit"),
    path("deletar/<int:pk>/", TradeDeleteView.as_view(), name="trade_delete"),
    path("captura/<int:pk>/", TradeScreenshotView.as_view(), name="trade_screenshot"),
]
