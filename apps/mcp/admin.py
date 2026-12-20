from django.contrib import admin

from apps.mcp.models import McpConnection, McpConnectionPublisher, McpToolCall


class ReadOnlyAdmin(admin.ModelAdmin):
    """Inspection only: no add, change or delete."""

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False

    def has_delete_permission(self, request, obj=None) -> bool:
        return False


class McpConnectionPublisherInline(admin.TabularInline):
    """The publishers a connection was granted (none are stored when it covers all of the user's)."""

    model = McpConnectionPublisher
    extra = 0
    can_delete = False
    fields = ("publisher",)
    readonly_fields = ("publisher",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("publisher")

    def has_add_permission(self, request, obj=None) -> bool:
        return False

    def has_change_permission(self, request, obj=None) -> bool:
        return False


@admin.register(McpConnection)
class McpConnectionAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "user",
        "application",
        "all_publishers",
        "publisher_names",
        "scope",
        "created_at",
        "last_used_at",
        "revoked_at",
    )
    list_filter = ("revoked_at", "all_publishers")
    list_select_related = ("user", "application")
    search_fields = ("user__email", "publishers__name")
    inlines = (McpConnectionPublisherInline,)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("publishers").distinct()

    @admin.display(description="Publishers")
    def publisher_names(self, obj: McpConnection) -> str:
        if obj.all_publishers:
            return "All"
        return ", ".join(publisher.name for publisher in obj.publishers.all())


@admin.register(McpToolCall)
class McpToolCallAdmin(ReadOnlyAdmin):
    list_display = (
        "id",
        "user",
        "publisher",
        "requested_publisher_id",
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
