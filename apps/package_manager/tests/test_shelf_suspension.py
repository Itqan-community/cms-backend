"""Itqan staff take a shelf down: its packages leave every consumer surface until reinstated."""

from model_bakery import baker

from apps.content.models import StatusChoice
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import Shelf
from apps.package_manager.services.shelf import ShelfService
from apps.package_manager.tests.shelf_helpers import make_package
from apps.publishers.models import Publisher
from apps.users.models import User


class ShelfSuspensionTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Community Center")
        self.shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")

    def test_suspend_where_assets_ready_should_draft_them_and_reinstate_should_restore(self):
        # Arrange
        ready = make_package(self.publisher, "ready", shelf=self.shelf)
        draft = make_package(self.publisher, "draft", shelf=self.shelf)
        draft.status = StatusChoice.DRAFT
        draft.save()

        # Act
        ShelfService().suspend(self.shelf, reason="Altered text")
        ready.refresh_from_db()
        suspended_status = ready.status
        ShelfService().reinstate(self.shelf)

        # Assert
        ready.refresh_from_db()
        draft.refresh_from_db()
        self.assertEqual(StatusChoice.DRAFT, suspended_status)
        self.assertEqual(StatusChoice.READY, ready.status)
        self.assertEqual(StatusChoice.DRAFT, draft.status)
        self.assertFalse(self.shelf.is_suspended)

    def test_suspend_where_package_resolved_by_gallery_should_hide_it(self):
        # Arrange
        make_package(self.publisher, "ready", shelf=self.shelf)

        # Act
        ShelfService().suspend(self.shelf, reason="Altered text")
        response = self.client.get("/cms-api/assets/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(0, response.json()["count"])

    def test_update_mushaf_where_shelf_suspended_and_status_ready_should_return_409(self):
        # Arrange
        asset = make_package(self.publisher, "ready", shelf=self.shelf)
        ShelfService().suspend(self.shelf, reason="Altered text")
        staff = User.objects.create_user(email="staff@example.com", name="Staff", is_staff=True)
        self.give_permission(staff, PermissionChoice.PORTAL_UPDATE_MUSHAF)
        self.authenticate_user(staff, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.patch(f"/portal/mushafs/{asset.slug}/", data={"status": "ready"}, format="multipart")

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("shelf_suspended", response.json()["error_name"])
