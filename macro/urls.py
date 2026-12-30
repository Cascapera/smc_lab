from django.urls import path

from . import views

app_name = "macro"

urlpatterns = [
    path("painel/", views.SMCDashboardView.as_view(), name="painel"),
    path("painel_demo/", views.SMCDashboardDemoView.as_view(), name="painel_demo"),
    path("painel/clean/", views.SMCCleanView.as_view(), name="painel_clean"),
    path("painel/clean/<slug:tempo>/", views.SMCCleanView.as_view(), name="painel_clean_tempo"),
    path("painel/replay/", views.ReplayView.as_view(), name="replay"),
    path("replay/dados/", views.replay_dados, name="replay_dados"),
    path("scores/", views.latest_scores, name="latest_scores"),
    path("variations/", views.latest_variations, name="latest_variations"),
    path("horizonte/<slug:tempo>/", views.horizonte, name="horizonte"),
]
