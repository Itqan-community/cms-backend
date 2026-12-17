from django.contrib import admin

from apps.mcp.models import McpConnection, McpToolCall


class ReadOnlyAdmin(admin.ModelAdmin):
    """Inspection only: no add, change or delete."""

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


@admin.register(McpConnection)
class McpConnectionAdmin(ReadOnlyAdmin):
    list_display = ("id", "user", "application", "publisher", "scope", "created_at", "last_used_at", "revoked_at")
    list_filter = ("revoked_at",)
    list_select_related = ("user", "application", "publisher")
    search_fields = ("user__email", "publisher__name")


@admin.register(McpToolCall)
class McpToolCallAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "user",
        "publisher",
        "client_id",
        "connection",
        "tool",
        "ok",
        "status",
        "duration_ms",
        "created_at",
    )
    list_filter = ("tool", "ok")
    list_select_related = ("user", "publisher", "connection")
    search_fields = ("user__email", "publisher__name", "client_id")
