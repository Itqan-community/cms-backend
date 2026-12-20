"""Which publishers an MCP connection may act on (spec §4.2, §4.4).

A user *can reach* a publisher when they are an active member of it, or are active Itqan staff (any
publisher). A connection's grant is either every publisher the user can reach at call time
(``all_publishers``, nothing stored) or exactly its ``McpConnectionPublisher`` rows. Either way each
publisher is still subject to the reach rule on every call, so a removed membership takes effect at once.
"""

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils.translation import gettext_lazy as _

from apps.mcp.models import McpConnection, McpConnectionPublisher
from apps.mcp.tools.base import ToolError
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User

NOT_IN_GRANT_MESSAGE = _(
    "This connection does not include publisher %(id)s. Call list_my_publishers to see the publishers it covers."
)
LOST_ACCESS_MESSAGE = _(
    "You are no longer a member of %(name)s. Ask its admin, or pick another publisher from list_my_publishers."
)


def reachable_q(user: User, lookup: str = "id") -> Q:
    """The "can reach" rule as a Q on ``lookup`` (``"id"`` filters Publisher itself).

    Membership is read as a subquery, not from the per-request id cache ``portal_publisher_q`` keeps on the
    user, so a membership removed mid-request is never served stale.
    """
    if user is None or not user.is_active:
        return Q(pk__in=[])
    if user.is_staff:
        return Q()
    members = PublisherMember.objects.filter(user=user, status=PublisherMember.StatusChoice.ACTIVE)
    return Q(**{f"{lookup}__in": members.values("publisher_id")})


def granted_reachable_publishers(connection: McpConnection) -> QuerySet[Publisher]:
    """The publishers the connection reaches now, by name."""
    reach = reachable_q(connection.user)
    publishers = Publisher.objects.filter(reach)
    if not connection.all_publishers:
        publishers = publishers.filter(
            Exists(McpConnectionPublisher.objects.filter(connection=connection, publisher=OuterRef("pk")))
        )
    return publishers.order_by("name")


def resolve_call_publisher(connection: McpConnection, publisher_id: int) -> Publisher:
    """The publisher a tool call acts on, or ``ToolError`` 403. One query."""
    user = connection.user
    publisher = (
        Publisher.objects.filter(pk=publisher_id)
        .annotate(
            in_grant=Exists(McpConnectionPublisher.objects.filter(connection=connection, publisher=OuterRef("pk"))),
            reachable=Exists(Publisher.objects.filter(pk=OuterRef("pk")).filter(reachable_q(user))),
        )
        .first()
    )
    if connection.all_publishers:
        if publisher is not None and publisher.reachable:
            return publisher
        raise ToolError(NOT_IN_GRANT_MESSAGE % {"id": publisher_id}, 403)
    if publisher is None or not publisher.in_grant:
        raise ToolError(NOT_IN_GRANT_MESSAGE % {"id": publisher_id}, 403)
    if not publisher.reachable:
        raise ToolError(LOST_ACCESS_MESSAGE % {"name": publisher.name}, 403)
    return publisher
