"""
Unify Error Responses from Django Ninja into a standard format.
This module provides a registrar to attach handlers to any NinjaAPI instance.
"""

from json import JSONDecodeError
import logging
from typing import Any

from django.conf import settings
from django.core.exceptions import TooManyFilesSent, ValidationError as DjangoValidationError
from django.http import Http404
from django.utils.translation import gettext as _
from ninja import NinjaAPI
from ninja.errors import AuthenticationError, HttpError, Throttled, ValidationError as NinjaValidationError
from rest_framework.exceptions import PermissionDenied
from rest_framework.serializers import as_serializer_error

from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse


def register_exception_handlers(api: NinjaAPI) -> None:
    @api.exception_handler(PermissionDenied)
    def handle_permission_denied(request, exc: PermissionDenied):
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](error_name="permission_denied", message=str(exc.detail)),
            status=403,
        )

    @api.exception_handler(ItqanError)
    def handle_itqan_error(request, exc: ItqanError):
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](error_name=exc.error_name, message=exc.message, extra=exc.extra),
            status=exc.status_code,
        )

    @api.exception_handler(NinjaValidationError)
    def handle_ninja_validation_error(request, exc: NinjaValidationError):
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](error_name="validation_error", message=_("Invalid Input"), extra=exc.errors),
            status=400,
        )

    @api.exception_handler(DjangoValidationError)
    def handle_django_validation_error(request, exc: DjangoValidationError):
        error: dict[str, list] = as_serializer_error(exc)
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](
                error_name="validation_error",
                message=_("Invalid Input"),
                extra=error["non_field_errors"],
            ),
            status=400,
        )

    @api.exception_handler(TooManyFilesSent)
    def handle_too_many_files(request, exc: TooManyFilesSent):
        # Raised while parsing a multipart body with more than DATA_UPLOAD_MAX_NUMBER_FILES files:
        # the client sent too much, so it is a 400 it can act on, not an internal error.
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](
                error_name="too_many_files",
                message=_("At most %(count)d files can be uploaded at once.")
                % {"count": settings.DATA_UPLOAD_MAX_NUMBER_FILES},
            ),
            status=400,
        )

    @api.exception_handler(Http404)
    def handle_django_404(request, exc: Http404):
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](error_name="not_found", message=exc.args[0]),
            status=404,
        )

    @api.exception_handler(AuthenticationError)
    def handle_ninja_authentication_error(request, exc: AuthenticationError):
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](
                error_name="authentication_error",
                message=exc.message or _("Authentication Error"),
            ),
            status=401,
        )

    @api.exception_handler(Throttled)
    def handle_throttled(request, exc: Throttled):
        # Raised by ninja's throttling when a client exceeds its rate budget.
        # Return our standard error shape (Throttled subclasses HttpError, so
        # without this it would hit the HttpError handler and crash on the
        # missing __cause__).
        response = api.create_response(
            request,
            NinjaErrorResponse[str, Any](
                error_name="throttled",
                message=_("Request was throttled. Too many requests."),
            ),
            status=429,
        )
        if exc.wait is not None:
            response["Retry-After"] = str(int(exc.wait) + 1)
        return response

    @api.exception_handler(HttpError)
    def handle_ninja_http_error(request, exc: HttpError):
        # ninja throws HttpError with `__cause__`
        # we should return this error to the user in our standard format
        # if one of Itqan developers uses HttpError they should be directed to use ItqanError instead
        cause = getattr(exc, "__cause__", None)
        if cause is None:
            raise AttributeError(f"Use ItqanError instead of {exc}")

        if isinstance(cause, JSONDecodeError):
            return api.create_response(
                request,
                NinjaErrorResponse[str, Any](error_name="invalid_json", message=str(exc)),
                status=400,
            )
        else:
            return api.create_response(
                request,
                NinjaErrorResponse[str, Any](error_name="http_error", message=exc.message),
                status=exc.status_code,
            )

    @api.exception_handler(Exception)
    def handle_generic_exception(request, exc: Exception):
        if settings.DEBUG or (request.user and getattr(request.user, "is_superuser", False)):
            # let it propagate to be handled by django, and show detailed error page
            raise exc
        logger = logging.getLogger(__name__)
        logger.error("Unhandled exception", exc_info=exc)
        # in production
        return api.create_response(
            request,
            NinjaErrorResponse[str, Any](
                error_name="internal_error",
                message=_("Something went wrong - Internal Server Error"),
            ),
            status=500,
        )
