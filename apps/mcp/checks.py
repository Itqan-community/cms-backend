from urllib.parse import urlsplit

from django.conf import settings
from django.core.checks import CheckMessage, Error

from apps.mcp.oauth import LOOPBACK_HOSTS


def check_mcp_resource_uri(app_configs: object = None, **kwargs: object) -> list[CheckMessage]:
    """With MCP on, MCP_RESOURCE_URI must be set explicitly (it also pins the OAuth issuer) and, outside DEBUG,
    name the public API host. Runs on ``migrate`` and ``check``, so a bad deploy stops before it serves."""
    if not settings.MCP_ENABLED:
        return []
    if not settings.MCP_RESOURCE_URI_CONFIGURED:
        return [
            Error(
                "MCP_ENABLED is on but MCP_RESOURCE_URI is not set.",
                hint="Set MCP_RESOURCE_URI to the MCP endpoint on the API host, e.g. https://api.cms.itqan.dev/mcp.",
                id="mcp.E001",
            )
        ]
    resource = urlsplit(settings.MCP_RESOURCE_URI)
    if resource.scheme not in ("http", "https") or not resource.hostname:
        return [Error(f"MCP_RESOURCE_URI {settings.MCP_RESOURCE_URI!r} is not an absolute URL.", id="mcp.E002")]
    if not settings.DEBUG and resource.hostname in LOOPBACK_HOSTS:
        return [
            Error(
                f"MCP_RESOURCE_URI {settings.MCP_RESOURCE_URI!r} points at a loopback host outside DEBUG.",
                hint="It sets the OAuth issuer every client sees; use the public API host.",
                id="mcp.E003",
            )
        ]
    return []
