from django.apps import AppConfig


class McpConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.mcp"

    def ready(self) -> None:
        from django.core import checks

        from apps.mcp.checks import check_mcp_resource_uri

        checks.register(check_mcp_resource_uri)
