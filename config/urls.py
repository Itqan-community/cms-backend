from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path
from django.utils import timezone
from django.views.generic import TemplateView
from oauth2_provider import urls as oauth2_urls

from apps.mcp.views import (
    McpProtectedResourceMetadataView,
    favicon,
    mcp_enabled_only,
    mcp_endpoint,
    mcp_icon,
    mcp_timing_upload,
    not_found,
)
from apps.mcp.views_oauth import FanarOAuthServerMetadataView, McpAwareAuthorizationView
from config.cms_api import cms_api, cms_auth_api
from config.developers_api import developers_api
from config.portal_api import portal_api
from config.tenant_api import tenant_api


def health_check(request):
    """Simple health check endpoint for deployment verification"""
    return JsonResponse(
        {
            "status": "healthy",
            "service": "Fanar API",
            "timestamp": str(timezone.now()),
        }
    )


urlpatterns = [
    path("health/", health_check, name="health_check"),
    # Django Admin
    path("django-admin/", admin.site.urls),
    # Django Allauth URLs
    path("accounts/", include("allauth.urls")),
    path("accounts/profile/", TemplateView.as_view(template_name="profile.html")),
    path("i18n/", include("django.conf.urls.i18n")),
    # MCP clients (spec §1): MCP authorize requests go to the web app's consent page, everything else to DOT.
    # Must come before the DOT include so it wins for /o/authorize/.
    path("o/authorize/", McpAwareAuthorizationView.as_view()),
    # DOT's RFC 8414 metadata, with "none" left out of the introspection auth methods (also mounted below).
    path("o/.well-known/oauth-authorization-server", FanarOAuthServerMetadataView.as_view()),
    path("o/.well-known/oauth-authorization-server/<path:issuer_path>", FanarOAuthServerMetadataView.as_view()),
    # DOT's protected-resource metadata under /o/ describes no resource Fanar serves and lists every scope.
    path("o/.well-known/oauth-protected-resource", not_found),
    path("o/.well-known/oauth-protected-resource/<path:resource_path>", not_found),
    path("o/", include(oauth2_urls)),
    # RFC 9728 protected-resource metadata for <api>/mcp, in the path-component form the 401 challenge names.
    # Not at the root: a document there must describe the resource <api> itself (RFC 9728 §3.3).
    # 404 while MCP_ENABLED is off, like the routes below that only MCP clients use.
    path(".well-known/oauth-protected-resource/mcp", mcp_enabled_only(McpProtectedResourceMetadataView.as_view())),
    # RFC 8414 path insertion for the issuer <api>/o, which both Claude clients fetch; DOT only serves
    # /o/.well-known/oauth-authorization-server.
    path(".well-known/oauth-authorization-server/o", mcp_enabled_only(FanarOAuthServerMetadataView.as_view())),
    # MCP endpoint (spec §1); 404 while MCP_ENABLED is off. Both forms: clients POST to the resource
    # identifier <api>/mcp, and APPEND_SLASH cannot redirect a POST. Before the "" developers API mount.
    path("mcp", mcp_endpoint),
    path("mcp/", mcp_endpoint),
    # Timing files sent with a start_recitation_timings_upload token instead of a bearer (apps/mcp/timing_files.py).
    path("mcp/uploads/timings/", mcp_timing_upload),
    # The Fanar icon for MCP clients (C16): named in serverInfo.icons, and the host's favicon.
    path("mcp/icon.png", mcp_icon),
    path("favicon.ico", favicon),
    # Internal API mount
    path("cms-api/", cms_api.urls),
    # Tenant API mount
    path("tenant/", tenant_api.urls),
    # Portal API mount
    path("portal/", portal_api.urls),
    # Public developers API mount
    path("", developers_api.urls),
    path("cms-api/auth/", include("allauth.headless.urls")),
    path("cms-api/auth/", cms_auth_api.urls),  # just to show documentation
]

# Serve media files in development
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)

    # Django Debug Toolbar
    if "debug_toolbar" in settings.INSTALLED_APPS:
        import debug_toolbar

        urlpatterns = [
            path("__debug__/", include(debug_toolbar.urls)),
        ] + urlpatterns
