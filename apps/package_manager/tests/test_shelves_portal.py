"""Portal: publishers manage their shelves and the assets on them."""

from django.contrib.auth.models import Group
from django.utils import timezone
from model_bakery import baker

from apps.content.models import CategoryChoice
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.package_manager.models import Shelf
from apps.package_manager.tests.shelf_helpers import make_package
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User


class ShelvesPortalTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Community Center")
        self.other_publisher = baker.make(Publisher, name="Other House")
        self.member = User.objects.create_user(email="member@example.com", name="Member")
        PublisherMember.objects.create(
            publisher=self.publisher,
            user=self.member,
            group=Group.objects.create(name="Community Center role"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

    def _login(self, *permissions: PermissionChoice) -> None:
        for permission in (PermissionChoice.PORTAL_ACCESS, *permissions):
            self.give_permission(self.member, permission)
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

    def _create(self, slug: str = "tafsirs") -> dict:
        response = self.client.post(
            "/portal/shelves/",
            data={"publisher_id": self.publisher.id, "slug": slug, "name": "Tafsirs"},
            format="json",
        )
        self.assertEqual(201, response.status_code, response.content)
        return response.json()

    def test_create_shelf_where_valid_should_use_publisher_slug_as_owner(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)

        # Act
        body = self._create()

        # Assert
        self.assertEqual(f"{self.publisher.slug}/tafsirs", body["address"])
        self.assertFalse(body["is_suspended"])

    def test_create_shelf_where_publisher_renamed_should_keep_first_owner(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        first_owner = self._create("tafsirs")["owner"]
        self.publisher.name_en = "Renamed Center"
        self.publisher.save()

        # Act
        body = self._create("translations")

        # Assert
        self.assertEqual(first_owner, body["owner"])

    def test_create_shelf_where_slug_invalid_should_return_400(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)

        # Act
        response = self.client.post(
            "/portal/shelves/",
            data={"publisher_id": self.publisher.id, "slug": "Bad Slug!", "name": "X"},
            format="json",
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("shelf_slug_invalid", response.json()["error_name"])

    def test_create_shelf_where_slug_taken_should_return_409(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        self._create("tafsirs")

        # Act
        response = self.client.post(
            "/portal/shelves/",
            data={"publisher_id": self.publisher.id, "slug": "tafsirs", "name": "Again"},
            format="json",
        )

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("shelf_slug_taken", response.json()["error_name"])

    def test_create_shelf_where_owner_held_by_other_publisher_should_return_409(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        Shelf.objects.create(publisher=self.other_publisher, owner=self.publisher.slug, slug="x", name="X")

        # Act
        response = self.client.post(
            "/portal/shelves/",
            data={"publisher_id": self.publisher.id, "slug": "tafsirs", "name": "Tafsirs"},
            format="json",
        )

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("shelf_owner_taken", response.json()["error_name"])

    def test_create_shelf_where_permission_missing_should_return_403(self):
        # Arrange
        self._login()

        # Act
        response = self.client.post(
            "/portal/shelves/",
            data={"publisher_id": self.publisher.id, "slug": "tafsirs", "name": "Tafsirs"},
            format="json",
        )

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_list_shelves_where_other_publisher_has_shelves_should_list_only_own(self):
        # Arrange
        self._login()
        Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        Shelf.objects.create(publisher=self.other_publisher, owner="theirs", slug="b", name="B")

        # Act
        response = self.client.get("/portal/shelves/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["mine/a"], [item["address"] for item in response.json()])

    def test_update_shelf_where_name_given_should_rename_and_keep_address(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")

        # Act
        response = self.client.patch(f"/portal/shelves/{shelf.id}/", data={"name": "Renamed"}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(("Renamed", "mine/a"), (response.json()["name"], response.json()["address"]))

    def test_delete_shelf_where_assets_on_it_should_return_409(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        make_package(self.publisher, "pkg", shelf=shelf)

        # Act
        response = self.client.delete(f"/portal/shelves/{shelf.id}/")

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("shelf_not_empty", response.json()["error_name"])

    def test_delete_shelf_where_empty_should_delete(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")

        # Act
        response = self.client.delete(f"/portal/shelves/{shelf.id}/")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertFalse(Shelf.objects.filter(pk=shelf.pk).exists())

    def test_add_shelf_asset_where_own_asset_should_put_it_on_shelf(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        asset = make_package(self.publisher, "pkg")

        # Act
        response = self.client.put(f"/portal/shelves/{shelf.id}/assets/{asset.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        asset.refresh_from_db()
        self.assertEqual(shelf.pk, asset.shelf_id)
        detail = self.client.get(f"/portal/shelves/{shelf.id}/").json()
        self.assertEqual(["pkg"], [item["slug"] for item in detail["assets"]])
        self.assertEqual(1, detail["package_count"])

    def test_add_shelf_asset_where_asset_of_other_publisher_should_return_404(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        asset = make_package(self.other_publisher, "theirs")

        # Act
        response = self.client.put(f"/portal/shelves/{shelf.id}/assets/{asset.id}/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_add_shelf_asset_where_recitation_should_return_400(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        recitation = baker.make(
            "content.Asset",
            publisher=self.publisher,
            category=CategoryChoice.RECITATION,
            reciter=baker.make("content.Reciter"),
            qiraah=baker.make("content.Qiraah"),
        )

        # Act
        response = self.client.put(f"/portal/shelves/{shelf.id}/assets/{recitation.id}/")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("category_not_installable", response.json()["error_name"])

    def test_add_shelf_asset_where_shelf_suspended_should_return_410(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(
            publisher=self.publisher, owner="mine", slug="a", name="A", suspended_at=timezone.now()
        )
        asset = make_package(self.publisher, "pkg")

        # Act
        response = self.client.put(f"/portal/shelves/{shelf.id}/assets/{asset.id}/")

        # Assert
        self.assertEqual(410, response.status_code, response.content)
        self.assertEqual("shelf_suspended", response.json()["error_name"])

    def test_remove_shelf_asset_where_on_shelf_should_make_it_official(self):
        # Arrange
        self._login(PermissionChoice.PORTAL_MANAGE_SHELVES)
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        asset = make_package(self.publisher, "pkg", shelf=shelf)

        # Act
        response = self.client.delete(f"/portal/shelves/{shelf.id}/assets/{asset.id}/")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        asset.refresh_from_db()
        self.assertIsNone(asset.shelf_id)

    def test_list_available_assets_where_some_on_shelves_should_list_free_installable_ones(self):
        # Arrange
        self._login()
        shelf = Shelf.objects.create(publisher=self.publisher, owner="mine", slug="a", name="A")
        make_package(self.publisher, "free")
        make_package(self.publisher, "shelved", shelf=shelf)

        # Act
        response = self.client.get(f"/portal/shelves/{shelf.id}/available-assets/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["free"], [item["slug"] for item in response.json()])
