from oauth2_provider.models import Application

from apps.core.tests.base import BaseTestCase
from apps.mcp.services.publishers import granted_reachable_publishers, resolve_call_publisher
from apps.mcp.tests.oauth_helpers import make_connection
from apps.mcp.tools.base import ToolError
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User


class PublishersServiceTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = User.objects.create_user(email="pub-svc@example.com", password="pass123", name="Svc")
        self.app = Application.objects.create(
            user=self.user,
            name="App",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )
        self.alpha = Publisher.objects.create(name="Alpha Publisher")
        self.beta = Publisher.objects.create(name="Beta Publisher")
        self.outside = Publisher.objects.create(name="Outside Publisher")
        self.alpha_member = self._join(self.alpha)
        self.beta_member = self._join(self.beta)

    def _join(self, publisher: Publisher) -> PublisherMember:
        return PublisherMember.objects.create(
            user=self.user,
            publisher=publisher,
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

    def _connection(self, publishers: list[Publisher], **fields: object):
        return make_connection(user=self.user, application=self.app, publishers=publishers, **fields)

    def _not_in_grant(self, publisher_id: int) -> str:
        return (
            f"This connection does not include publisher {publisher_id}. "
            "Call list_my_publishers to see the publishers it covers."
        )

    def test_resolve_call_publisher_where_in_grant_and_member_should_return_it(self) -> None:
        # Arrange
        connection = self._connection([self.alpha, self.beta])

        # Act
        result = resolve_call_publisher(connection, self.alpha.id)

        # Assert
        self.assertEqual(result.id, self.alpha.id)

    def test_resolve_call_publisher_where_not_in_grant_should_raise_not_in_grant(self) -> None:
        # Arrange
        connection = self._connection([self.alpha])

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.beta.id)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), self._not_in_grant(self.beta.id))

    def test_resolve_call_publisher_where_id_does_not_exist_should_raise_same_message(self) -> None:
        # Arrange
        connection = self._connection([self.alpha])

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, 999999)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), self._not_in_grant(999999))

    def test_resolve_call_publisher_where_membership_removed_should_raise_lost_access(self) -> None:
        # Arrange
        connection = self._connection([self.alpha, self.beta])
        self.beta_member.delete()

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.beta.id)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(
            str(ctx.exception),
            "You are no longer a member of Beta Publisher. Ask its admin, or pick another publisher from "
            "list_my_publishers.",
        )

    def test_resolve_call_publisher_where_staff_without_membership_should_return_it(self) -> None:
        # Arrange
        self.user.is_staff = True
        self.user.save()
        connection = self._connection([self.outside])

        # Act
        result = resolve_call_publisher(connection, self.outside.id)

        # Assert
        self.assertEqual(result.id, self.outside.id)

    def test_resolve_call_publisher_should_use_one_query(self) -> None:
        # Arrange
        connection = self._connection([self.alpha])

        # Act
        with self.assertNumQueries(1):
            resolve_call_publisher(connection, self.alpha.id)

        # Assert (the query count is asserted by the context manager above)

    def test_granted_reachable_publishers_where_one_membership_removed_should_leave_it_out(self) -> None:
        # Arrange
        connection = self._connection([self.beta, self.alpha])
        self.beta_member.delete()

        # Act
        result = list(granted_reachable_publishers(connection))

        # Assert
        self.assertEqual([p.id for p in result], [self.alpha.id])

    def test_resolve_call_publisher_where_all_and_publisher_joined_after_approval_should_return_it(self) -> None:
        # Arrange
        connection = self._connection([], all_publishers=True)
        self._join(self.outside)

        # Act
        result = resolve_call_publisher(connection, self.outside.id)

        # Assert
        self.assertEqual(result.id, self.outside.id)

    def test_resolve_call_publisher_where_all_and_staff_and_publisher_created_after_approval_should_return_it(
        self,
    ) -> None:
        # Arrange
        self.user.is_staff = True
        self.user.save()
        connection = self._connection([], all_publishers=True)
        created_later = Publisher.objects.create(name="Created Later")

        # Act
        result = resolve_call_publisher(connection, created_later.id)

        # Assert
        self.assertEqual(result.id, created_later.id)

    def test_resolve_call_publisher_where_all_and_not_member_should_raise_not_in_grant_without_name(self) -> None:
        # Arrange
        connection = self._connection([], all_publishers=True)

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.outside.id)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), self._not_in_grant(self.outside.id))
        self.assertNotIn(self.outside.name, str(ctx.exception))

    def test_resolve_call_publisher_where_list_and_publisher_joined_after_approval_should_raise_not_in_grant(
        self,
    ) -> None:
        # Arrange
        connection = self._connection([self.alpha])
        self._join(self.outside)

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.outside.id)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), self._not_in_grant(self.outside.id))

    def test_resolve_call_publisher_where_user_inactive_on_list_connection_should_raise_lost_access(self) -> None:
        # Arrange
        connection = self._connection([self.alpha])
        self.user.is_active = False
        self.user.save()

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.alpha.id)
        reachable = list(granted_reachable_publishers(connection))

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("Alpha Publisher", str(ctx.exception))
        self.assertEqual(reachable, [])

    def test_resolve_call_publisher_where_membership_pending_should_raise_lost_access(self) -> None:
        # Arrange
        connection = self._connection([self.alpha])
        self.alpha_member.status = PublisherMember.StatusChoice.PENDING
        self.alpha_member.save()

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.alpha.id)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(
            str(ctx.exception),
            "You are no longer a member of Alpha Publisher. Ask its admin, or pick another publisher from "
            "list_my_publishers.",
        )

    def test_resolve_call_publisher_where_all_and_staff_without_membership_should_return_it(self) -> None:
        # Arrange
        self.user.is_staff = True
        self.user.save()
        connection = self._connection([], all_publishers=True)

        # Act
        result = resolve_call_publisher(connection, self.outside.id)

        # Assert
        self.assertEqual(result.id, self.outside.id)

    def test_resolve_call_publisher_where_all_and_inactive_staff_should_raise_not_in_grant_without_name(self) -> None:
        # Arrange
        self.user.is_staff = True
        self.user.is_active = False
        self.user.save()
        connection = self._connection([], all_publishers=True)

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.outside.id)

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), self._not_in_grant(self.outside.id))
        self.assertNotIn(self.outside.name, str(ctx.exception))

    def test_resolve_call_publisher_where_granted_on_another_connection_should_raise_not_in_grant(self) -> None:
        # Arrange
        connection = self._connection([self.alpha])
        self._connection([self.beta])

        # Act
        with self.assertRaises(ToolError) as ctx:
            resolve_call_publisher(connection, self.beta.id)
        listed = [p.id for p in granted_reachable_publishers(connection)]

        # Assert
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(str(ctx.exception), self._not_in_grant(self.beta.id))
        self.assertEqual(listed, [self.alpha.id])
