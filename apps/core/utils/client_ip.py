from django.http import HttpRequest


def client_ip(request: HttpRequest) -> str | None:
    """The visitor's IP. Caddy sets X-Forwarded-For from Cloudflare's CF-Connecting-IP."""
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[0].strip() or request.META.get("REMOTE_ADDR")


def client_country(request: HttpRequest) -> str:
    """The visitor's country code from Cloudflare's CF-IPCountry header, or "" when it is absent."""
    return request.headers.get("cf-ipcountry", "").strip()[:2].upper()
