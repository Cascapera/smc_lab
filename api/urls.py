from django.urls import include, path
from rest_framework.routers import SimpleRouter

from . import views

app_name = "api"

router = SimpleRouter()
router.register("trades", views.TradeViewSet, basename="trade")

urlpatterns = [
    path("auth/login/", views.LoginView.as_view(), name="login"),
    path("auth/refresh/", views.RefreshView.as_view(), name="refresh"),
    path("auth/register/", views.RegisterView.as_view(), name="register"),
    path("auth/logout/", views.LogoutView.as_view(), name="logout"),
    path("me/", views.MeView.as_view(), name="me"),
    path("me/delete/", views.DeleteAccountView.as_view(), name="delete_account"),
    path("subscription/", views.SubscriptionView.as_view(), name="subscription"),
    path("devices/", views.DeviceView.as_view(), name="devices"),
    path("summary/", views.SummaryView.as_view(), name="summary"),
    path("dashboard/", views.DashboardView.as_view(), name="dashboard"),
    path("macro/", views.MacroView.as_view(), name="macro"),
    path("", include(router.urls)),
]
