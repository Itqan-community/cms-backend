from ninja import Schema
from pydantic import AwareDatetime, Field, StrictInt

from apps.mcp.constants import MCP_MAX_PUBLISHERS_PER_CONNECTION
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
    is_staff: bool = Field(
        description="True for an Itqan staff user, who reaches every publisher: say so next to the "
        "all-publishers choice."
    )
    redirect_host: str = Field(description="Host the browser returns to after the decision.")


class AuthorizationDecisionIn(Schema):
    query: str = Field(description="The authorize request's query string, exactly as the consent page got it.")
    publisher_ids: list[StrictInt] = Field(
        default_factory=list,
        max_length=2 * MCP_MAX_PUBLISHERS_PER_CONNECTION,
        description="Publishers this connection covers (at least one unless all_publishers). Not used on deny "
        "or with all_publishers, but must still be integers and at most twice the per-connection cap.",
    )
    all_publishers: bool = Field(
        default=False,
        description="Cover every publisher the user can reach now or later; no publisher_ids are stored.",
    )
    scopes: list[str] = Field(description="Granted scopes: a subset of the requested ones that includes mcp:read.")
    allow: bool


class AuthorizationDecisionOut(Schema):
    redirect_to: str = Field(description="Send the browser here (the client's callback with a code or an error).")


class McpConnectionOut(Schema):
    id: int
    client_host: str | None
    client_name: str
    publishers: list[PublisherChoiceOut] = Field(
        description="Publishers the connection was granted, by name. Empty when all_publishers."
    )
    all_publishers: bool = Field(description="True when it covers every publisher the user can reach, live.")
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
    def resolve_publishers(obj: McpConnection) -> list[PublisherChoiceOut]:
        # Prefetched by name; empty for an all-publishers connection.
        return [PublisherChoiceOut(id=p.id, name=p.name) for p in obj.publishers.all()]

    @staticmethod
    def resolve_scopes(obj: McpConnection) -> list[str]:
        return obj.scope.split()
