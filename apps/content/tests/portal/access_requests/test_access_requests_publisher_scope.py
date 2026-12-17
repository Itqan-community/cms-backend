"""Access requests are decided at the asset's own publisher, not at the selected one (X-Tenant).

The reviewer below belongs to two publishers: at ``reviewing`` their role may accept, reject and
manage the settings; at ``weak`` it may only view. Selecting ``reviewing`` must never let them act
on ``weak``'s requests or settings.
"""

from unittest.mock import patch

from django.db import connection
from django.db.models import Q
from django.test.utils import CaptureQueriesContext
from model_bakery import baker
from rest_framework.exceptions import PermissionDenied

from apps.content.models import Asset, AssetAccess, AssetAccessRequest, CategoryChoice, LicenseChoice, StatusChoice
from apps.content.repositories.access_request import AssetAccessRequestRepository
from apps.content.services.asset_access import AssetAccessRequestService
from apps.core.ninja_utils.errors import ItqanError
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import publisher_role
from apps.users.models import User

P = PermissionChoice


class AccessRequestsPublisherScopeTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.reviewing = baker.make(Publisher, auto_accept_access_requests=False)
        self.weak = baker.make(Publisher, auto_accept_access_requests=False)
        self.reviewer = baker.make(User, is_staff=False)
        PublisherMember.objects.create(
            user=self.reviewer,
            publisher=self.reviewing,
            group=publisher_role(
                self.reviewing,
                "Reviewer",
                P.PORTAL_VIEW_ACCESS_REQUESTS,
                P.PORTAL_ACCEPT_OR_REJECT_ACCESS_REQUESTS,
                P.PORTAL_MANAGE_ACCESS_REQUESTS_SETTINGS,
            ),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        PublisherMember.objects.create(
            user=self.reviewer,
            publisher=self.weak,
            group=publisher_role(self.weak, "Viewer", P.PORTAL_VIEW_ACCESS_REQUESTS),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.developer = baker.make(User)
        self.own_request = self._make_request(self._make_asset(self.reviewing))
        self.weak_request = self._make_request(self._make_asset(self.weak))

    @staticmethod
    def _make_asset(publisher: Publisher) -> Asset:
        return Asset.objects.create(
            name="Scoped asset",
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.MUSHAF,
            license=LicenseChoice.CC0,
            file_size="1 MB",
            format="pdf",
            description="desc",
            language="en",
        )

    def _make_request(self, asset: Asset) -> AssetAccessRequest:
        return AssetAccessRequest.objects.create(
            developer_user=self.developer,
            asset=asset,
            developer_access_reason="I need this for research",
            intended_use=AssetAccessRequest.IntendedUseChoice.NON_COMMERCIAL,
        )

    def _select(self, publisher: Publisher) -> None:
        self.authenticate_user(self.reviewer, HTTP_X_TENANT=str(publisher.id))

    # --- accept / reject ---

    def test_accept_access_request_where_reviewer_selects_another_publisher_should_return_404(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.post(f"/portal/access-requests/{self.weak_request.id}/accept/")

        # Assert
        self.assertEqual(404, resp.status_code, resp.content)
        self.assertEqual("not_found", resp.json()["error_name"])
        self.weak_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, self.weak_request.status)
        self.assertFalse(AssetAccess.objects.filter(asset=self.weak_request.asset).exists())

    def test_reject_access_request_where_reviewer_selects_another_publisher_should_return_404(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.post(
            f"/portal/access-requests/{self.weak_request.id}/reject/", {"rejection_reason": "No"}, format="json"
        )

        # Assert
        self.assertEqual(404, resp.status_code, resp.content)
        self.assertEqual("not_found", resp.json()["error_name"])
        self.weak_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, self.weak_request.status)

    def test_accept_access_request_where_reviewer_selects_the_assets_publisher_without_rights_should_return_403(self):
        # Arrange
        self._select(self.weak)

        # Act
        resp = self.client.post(f"/portal/access-requests/{self.weak_request.id}/accept/")

        # Assert
        self.assertEqual(403, resp.status_code, resp.content)
        self.assertEqual("permission_denied", resp.json()["error_name"])
        self.weak_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, self.weak_request.status)

    def test_accept_access_request_where_reviewer_selects_own_publisher_should_grant_access(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.post(f"/portal/access-requests/{self.own_request.id}/accept/")

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.own_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.APPROVED, self.own_request.status)
        self.assertEqual(self.reviewer.id, self.own_request.approved_by_id)
        self.assertTrue(AssetAccess.objects.filter(asset_access_request=self.own_request).exists())

    def test_reject_access_request_where_reviewer_selects_own_publisher_should_reject(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.post(
            f"/portal/access-requests/{self.own_request.id}/reject/", {"rejection_reason": "No"}, format="json"
        )

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.own_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.REJECTED, self.own_request.status)

    def test_accept_access_request_where_staff_selects_no_publisher_should_grant_access(self):
        # Arrange
        staff = baker.make(User, is_staff=True)
        self.give_permission(staff, P.PORTAL_ACCEPT_OR_REJECT_ACCESS_REQUESTS)
        self.authenticate_user(staff)

        # Act
        resp = self.client.post(f"/portal/access-requests/{self.weak_request.id}/accept/")

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.weak_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.APPROVED, self.weak_request.status)

    def test_accept_where_asset_moved_to_a_publisher_the_reviewer_cannot_review_should_raise_403(self):
        # Arrange — the scope matched before the asset moved (e.g. the MCP preflight check); the
        # decision itself must still be refused at the asset's current publisher.
        service = AssetAccessRequestService(AssetAccessRequestRepository())

        # Act
        with self.assertRaises(PermissionDenied):
            service.accept(self.reviewer, self.weak_request.id, publisher_q=Q())

        # Assert
        self.weak_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, self.weak_request.status)

    # --- list / detail ---

    def test_list_access_requests_where_reviewer_selects_a_publisher_should_show_only_its_requests(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.get("/portal/access-requests/")

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.assertEqual([self.own_request.id], [row["id"] for row in resp.json()["results"]])

    def test_list_access_requests_where_page_grows_should_not_add_queries(self):
        # Arrange
        self._select(self.reviewing)
        self.client.get("/portal/access-requests/")  # warm the per-process caches
        with CaptureQueriesContext(connection) as one_row:
            self.client.get("/portal/access-requests/")
        for _ in range(5):
            self._make_request(self._make_asset(self.reviewing))

        # Act
        with CaptureQueriesContext(connection) as six_rows:
            resp = self.client.get("/portal/access-requests/")

        # Assert
        self.assertEqual(6, resp.json()["count"])
        self.assertEqual(len(one_row), len(six_rows))

    def test_get_access_request_where_reviewer_selects_another_publisher_should_return_404(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.get(f"/portal/access-requests/{self.weak_request.id}/")

        # Assert
        self.assertEqual(404, resp.status_code, resp.content)
        self.assertEqual("not_found", resp.json()["error_name"])

    def test_get_access_request_where_view_is_held_only_globally_without_tenant_should_still_work(self):
        # Arrange — no X-Tenant: only global permissions apply, and they apply at every publisher
        member = baker.make(User, is_staff=False)
        PublisherMember.objects.create(
            user=member,
            publisher=self.weak,
            group=publisher_role(self.weak, "Nothing"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.give_permission(member, P.PORTAL_VIEW_ACCESS_REQUESTS)
        self.authenticate_user(member)

        # Act
        resp = self.client.get(f"/portal/access-requests/{self.weak_request.id}/")

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)

    # --- settings ---

    def test_set_access_requests_settings_where_reviewer_selects_another_publisher_should_return_403(self):
        # Arrange
        self._select(self.reviewing)

        # Act
        resp = self.client.put(
            f"/portal/publishers/{self.weak.id}/access-requests-settings/",
            {"auto_accept_access_requests": True},
            format="json",
        )

        # Assert
        self.assertEqual(403, resp.status_code, resp.content)
        self.assertEqual("permission_denied", resp.json()["error_name"])
        self.weak.refresh_from_db()
        self.assertFalse(self.weak.auto_accept_access_requests)

    def test_get_access_requests_settings_where_path_publisher_role_cannot_view_should_return_403(self):
        # Arrange — VIEW at the selected publisher, none at the one in the path
        outsider_role_publisher = baker.make(Publisher)
        PublisherMember.objects.create(
            user=self.reviewer,
            publisher=outsider_role_publisher,
            group=publisher_role(outsider_role_publisher, "Nothing"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self._select(self.reviewing)

        # Act
        resp = self.client.get(f"/portal/publishers/{outsider_role_publisher.id}/access-requests-settings/")

        # Assert
        self.assertEqual(403, resp.status_code, resp.content)
        self.assertEqual("permission_denied", resp.json()["error_name"])

    def test_set_access_requests_settings_where_role_may_manage_at_path_publisher_should_save(self):
        # Arrange — the right is checked at the path publisher, whichever one is selected
        self._select(self.weak)

        # Act
        resp = self.client.put(
            f"/portal/publishers/{self.reviewing.id}/access-requests-settings/",
            {"auto_accept_access_requests": True},
            format="json",
        )

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.reviewing.refresh_from_db()
        self.assertTrue(self.reviewing.auto_accept_access_requests)

    def test_accept_where_request_moved_to_another_asset_after_the_asset_lock_should_not_decide(self):
        # Arrange: the asset lock found the request on ``reviewing``'s asset, then an admin edit moved the request
        # to ``weak``'s asset before the request row was locked. The check must not run at the stale publisher.
        service = AssetAccessRequestService(AssetAccessRequestRepository())
        stale_asset = self.own_request.asset

        # Act
        with patch.object(AssetAccessRequestRepository, "get_request_asset_for_update", return_value=stale_asset):
            with self.assertRaises(ItqanError) as ctx:
                service.accept(self.reviewer, self.weak_request.id)

        # Assert
        self.assertEqual(404, ctx.exception.status_code)
        self.weak_request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, self.weak_request.status)

    def test_set_access_requests_settings_where_staff_holds_the_permission_at_the_selected_publisher_should_save(self):
        # Arrange: staff whose only role is at their own publisher, which they select (X-Tenant), as for accept.
        staff = baker.make(User, is_staff=True)
        PublisherMember.objects.create(
            user=staff,
            publisher=self.reviewing,
            group=publisher_role(self.reviewing, "Staff reviewer", P.PORTAL_MANAGE_ACCESS_REQUESTS_SETTINGS),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(staff, HTTP_X_TENANT=str(self.reviewing.id))

        # Act
        resp = self.client.put(
            f"/portal/publishers/{self.weak.id}/access-requests-settings/",
            {"auto_accept_access_requests": True},
            format="json",
        )

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.weak.refresh_from_db()
        self.assertTrue(self.weak.auto_accept_access_requests)

    def test_set_access_requests_settings_where_staff_lacks_the_permission_should_return_403(self):
        # Arrange: staff with no settings permission anywhere.
        staff = baker.make(User, is_staff=True)
        self.authenticate_user(staff, HTTP_X_TENANT=str(self.reviewing.id))

        # Act
        resp = self.client.put(
            f"/portal/publishers/{self.weak.id}/access-requests-settings/",
            {"auto_accept_access_requests": True},
            format="json",
        )

        # Assert
        self.assertEqual(403, resp.status_code, resp.content)
        self.weak.refresh_from_db()
        self.assertFalse(self.weak.auto_accept_access_requests)

    def test_set_access_requests_settings_where_staff_holds_the_permission_should_save_any_publisher(self):
        # Arrange
        staff = baker.make(User, is_staff=True)
        self.give_permission(staff, P.PORTAL_MANAGE_ACCESS_REQUESTS_SETTINGS)
        self.authenticate_user(staff)

        # Act
        resp = self.client.put(
            f"/portal/publishers/{self.weak.id}/access-requests-settings/",
            {"auto_accept_access_requests": True},
            format="json",
        )

        # Assert
        self.assertEqual(200, resp.status_code, resp.content)
        self.weak.refresh_from_db()
        self.assertTrue(self.weak.auto_accept_access_requests)
