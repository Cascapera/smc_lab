from django.contrib import admin

from trader_portal.admin_site import admin_site

from .models import AccessToken, OAuthClient, Promocao, ToolCall


@admin.register(Promocao, site=admin_site)
class PromocaoAdmin(admin.ModelAdmin):
    list_display = ("__str__", "inicio", "fim")


class SomenteLeitura(admin.ModelAdmin):
    """Só consulta: nada aqui faz sentido criado ou editado à mão."""

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OAuthClient, site=admin_site)
class OAuthClientAdmin(SomenteLeitura):
    list_display = ("client_name", "client_id", "token_endpoint_auth_method", "created_at")
    exclude = ("client_secret_hash",)


@admin.register(AccessToken, site=admin_site)
class AccessTokenAdmin(SomenteLeitura):
    list_display = ("user", "client", "created_at", "last_used_at", "rotated_at", "revoked_at")
    list_select_related = ("user", "client")
    exclude = ("access_hash", "refresh_hash", "password_hash")


@admin.register(ToolCall, site=admin_site)
class ToolCallAdmin(SomenteLeitura):
    list_display = ("created_at", "user", "client", "tool", "ok", "duration_ms")
    list_filter = ("tool", "ok")
    list_select_related = ("user", "client")
    date_hierarchy = "created_at"
