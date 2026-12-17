from ninja import Schema
from pydantic import AwareDatetime, Field

from apps.mcp.models import McpConnection
from apps.mcp.services.consent import connection_client_host


class PublisherChoiceOut(Schema):
    id: int
    name: str


class AuthorizationSummaryOut(Schema):
    client_host: str | None = Field(
        description="Verified host of the client's metadata-document URL, e.g. claude.ai. Show this as the "
        "client's identity. Null for a client pre-registered by Itqan staff (an app an active staff user owns)."
    )
    client_name: str = Field(description="Name the client gave itself (or staff registered). Secondary text only.")
    preregistered: bool = Field(
        description="True when the client is an app an active Itqan staff user owns, not a metadata-document URL."
    )
    scopes: list[str] = Field(description="Requested scopes. Offer mcp:write as an opt-in that is off by default.")
    publishers: list[PublisherChoiceOut] = Field(description="Publishers the user may connect, by name.")
    redirect_host: str = Field(description="Host the browser returns to after the decision.")


class AuthorizationDecisionIn(Schema):
    query: str = Field(description="The authorize request's query string, exactly as the consent page got it.")
    publisher_id: int
    scopes: list[str] = Field(description="Granted scopes: a subset of the requested ones that includes mcp:read.")
    allow: bool


class AuthorizationDecisionOut(Schema):
    redirect_to: str = Field(description="Send the browser here (the client's callback with a code or an error).")


class McpConnectionOut(Schema):
    id: int
    client_host: str | None
    client_name: str
    publisher_name: str
    scopes: list[str]
    created_at: AwareDatetime
    last_used_at: AwareDatetime | None

    @staticmethod
    def resolve_client_host(obj: McpConnection) -> str | None:
        return connection_client_host(obj.application)

    @staticmethod
    def resolve_client_name(obj: McpConnection) -> str:
        return obj.application.name

    @staticmethod
    def resolve_publisher_name(obj: McpConnection) -> str:
        return obj.publisher.name

    @staticmethod
    def resolve_scopes(obj: McpConnection) -> list[str]:
        return obj.scope.split()
