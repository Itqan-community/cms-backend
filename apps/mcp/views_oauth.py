"""DOT's ``/o/authorize/`` with MCP requests sent to the Fanar web app's consent page (spec §1 step 4, S2, S4, S8).

DOT's built-in approval page has no publisher choice, shows the client's self-chosen name and can grant
any scope, so it must never grant an MCP scope or an MCP-resource code. Every MCP request, GET or POST,
signed in or not, is redirected to ``MCP_CONSENT_URL`` with the OAuth parameters unchanged, or answered 404
while ``MCP_ENABLED`` is off. Everything else (the documented developer flow) runs through DOT exactly as before.
"""

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound, HttpResponseRedirect
from oauth2_provider.views import AuthorizationView

from apps.mcp.oauth import is_mcp_authorization_request

# Fields DOT's approval form adds to the OAuth parameters; they mean nothing to the consent page.
_FORM_ONLY_FIELDS = ("csrfmiddlewaretoken", "allow")


class McpAwareAuthorizationView(AuthorizationView):
    def dispatch(self, request: HttpRequest, *args: object, **kwargs: object) -> HttpResponse:
        # DOT's form posts to the same URL, so a POST carries the query string too: check both.
        sources = [request.GET, request.POST] if request.method == "POST" else [request.GET]
        if any(is_mcp_authorization_request(params) for params in sources):
            if not settings.MCP_ENABLED:
                return HttpResponseNotFound()
            return HttpResponseRedirect(consent_url(request))
        return super().dispatch(request, *args, **kwargs)


def consent_url(request: HttpRequest) -> str:
    """``MCP_CONSENT_URL`` with the request's OAuth parameters.

    A GET keeps its query string exactly as the client sent it. A POST (DOT's approval form) is re-encoded
    from its form fields, which are what DOT would have acted on, minus the form's own fields.
    """
    if request.method == "POST":
        params = request.POST.copy()
        for field in _FORM_ONLY_FIELDS:
            params.pop(field, None)
        query = params.urlencode()
    else:
        query = request.META.get("QUERY_STRING", "")
    separator = "&" if "?" in settings.MCP_CONSENT_URL else "?"
    return f"{settings.MCP_CONSENT_URL}{separator}{query}"
