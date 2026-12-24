from datetime import UTC, datetime, time
from typing import Literal

from django.conf import settings
from django.db import transaction
from ninja import Schema
from pydantic import AwareDatetime

from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.usage_tracking.models import UsageApp
from apps.usage_tracking.services.usage_apps import app_for_key, last_used_by_app, set_app_slug
from apps.users.services.api_key import ApiKeyService

router = ItqanRouter(tags=[NinjaTag.AUTH])

_service = ApiKeyService()


class ApiKeyOutSchema(Schema):
    id: str
    name: str
    revoked: bool
    expiry_date: AwareDatetime | None = None
    created: AwareDatetime
    # Public app slug appended to file URLs (`?c=`) so usage is attributed to this key's app.
    app_slug: str | None = None
    # Latest hour (or day) of recorded traffic for this key's app; null when it has none yet.
    last_used_at: AwareDatetime | None = None

    @staticmethod
    def resolve_app_slug(obj) -> str | None:
        # django-ninja >= 1.6 also runs resolvers when the schema is built from kwargs (obj is a dict).
        if isinstance(obj, dict):
            return obj.get("app_slug")
        if hasattr(obj, "app_slug_value"):  # annotated by the list query
            return obj.app_slug_value
        return UsageApp.objects.filter(api_key_id=obj.id).values_list("slug", flat=True).first()

    @staticmethod
    def resolve_last_used_at(obj) -> datetime | None:
        if isinstance(obj, dict):
            return obj.get("last_used_at")
        if hasattr(obj, "last_hourly"):  # annotated by the list query
            daily = obj.last_daily and datetime.combine(obj.last_daily, time.min, tzinfo=UTC)
            return max((value for value in (obj.last_hourly, daily) if value), default=None)
        app_id = UsageApp.objects.filter(api_key_id=obj.id).values_list("id", flat=True).first()
        return last_used_by_app([app_id]).get(app_id) if app_id else None


class ApiKeyCreatedOutSchema(ApiKeyOutSchema):
    key: str  # plaintext — returned once only, never stored in plaintext


class ApiKeyCreateInSchema(Schema):
    name: str
    expiry_date: AwareDatetime | None = None


class ApiKeyPatchInSchema(Schema):
    name: str | None = None
    expiry_date: AwareDatetime | None = None
    revoked: bool | None = None
    app_slug: str | None = None


if settings.ENABLE_API_KEY_AUTH:

    @router.post(
        "api-keys/",
        response={
            201: ApiKeyCreatedOutSchema,
            400: NinjaErrorResponse[Literal["invalid_api_key_name"]]
            | NinjaErrorResponse[Literal["api_key_name_taken"]],
        },
        summary="Create API Key",
        description="Create a new API key. This key is a public application identifier, not a "
        "secret, it is safe to embed in frontend or mobile client code. The key can be "
        "re-viewed later from the dashboard.",
    )
    def create_api_key(request: Request, data: ApiKeyCreateInSchema):
        api_key, raw_key = _service.create(request.user, data.name, expiry_date=data.expiry_date)
        return 201, ApiKeyCreatedOutSchema(
            id=api_key.id,
            name=api_key.name,
            revoked=api_key.revoked,
            expiry_date=api_key.expiry_date,
            created=api_key.created,
            app_slug=app_for_key(api_key).slug,
            key=raw_key,
        )

    @router.get(
        "api-keys/",
        response=list[ApiKeyOutSchema],
        summary="List API Keys",
    )
    def list_api_keys(request: Request):
        return _service.list(request.user)

    @router.get(
        "api-keys/{key_id}/",
        response={
            200: ApiKeyOutSchema,
            404: NinjaErrorResponse[Literal["api_key_not_found"]],
        },
        summary="Get API Key",
    )
    def get_api_key(request: Request, key_id: str):
        return _service.get(request.user, key_id)

    @router.patch(
        "api-keys/{key_id}/",
        response={
            200: ApiKeyOutSchema,
            400: NinjaErrorResponse[Literal["invalid_api_key_name"]]
            | NinjaErrorResponse[Literal["api_key_name_taken"]]
            | NinjaErrorResponse[Literal["api_key_revoke_irreversible"]]
            | NinjaErrorResponse[Literal["invalid_app_slug"]]
            | NinjaErrorResponse[Literal["app_slug_taken"]],
            404: NinjaErrorResponse[Literal["api_key_not_found"]],
        },
        summary="Update API Key",
    )
    def update_api_key(request: Request, key_id: str, data: ApiKeyPatchInSchema):
        fields = data.model_dump(exclude_unset=True)
        slug = fields.pop("app_slug", None)
        # One transaction: a rejected slug must not leave the new name saved.
        with transaction.atomic():
            api_key = _service.update(request.user, key_id, fields) if fields else _service.get(request.user, key_id)
            if slug is not None:
                set_app_slug(api_key, slug)
        return api_key

    @router.delete(
        "api-keys/{key_id}/",
        response={
            204: None,
            404: NinjaErrorResponse[Literal["api_key_not_found"]],
        },
        summary="Delete API Key",
    )
    def delete_api_key(request: Request, key_id: str):
        _service.delete(request.user, key_id)
        return 204, None
