"""POST /issue-reports/: apps report a mistake in an asset for one of their users."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from model_bakery import baker

from apps.content.api.public import issue_reports as public_issue_reports
from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    CategoryChoice,
    ContentIssueReport,
    Qiraah,
    Reciter,
    StatusChoice,
)
from apps.content.tests.served_tracks import ServeNewRecitationsMixin
from apps.core.ninja_utils.throttle import PublicIssueReportAppRateThrottle, PublicIssueReportEndUserRateThrottle
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.usage_tracking.models import UsageApp
from apps.users.models import APIKey, User

URL = "/issue-reports/"
DESCRIPTION = "The recitation of this ayah stops before its last word."


def _route_throttle(throttle_class: type):
    """The instance the route uses: ninja reads a throttle's rate once, when the route is declared."""
    operation = public_issue_reports.router.path_operations["issue-reports/"].operations[0]
    return next(t for t in operation.throttle_objects if isinstance(t, throttle_class))


class PublicIssueReportApiTests(ServeNewRecitationsMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.publisher = Publisher.objects.create(name="Publisher")
        self.developer = User.objects.create_user(email="dev@example.com", password="password123", name="Dev")
        self.asset = self._asset("open-recitation")

    def _asset(self, slug: str, **fields) -> Asset:
        return Asset.objects.create(
            name=slug,
            slug=slug,
            publisher=self.publisher,
            status=fields.pop("status", StatusChoice.READY),
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=Reciter.objects.create(name=f"Reciter {slug}"),
            qiraah=Qiraah.objects.create(name=f"Qiraah {slug}"),
            **fields,
        )

    def _authenticate_with_api_key(self, name: str = "Quran Player") -> APIKey:
        api_key, raw_key = APIKey.objects.create_key(name=name, user=self.developer)
        self.client.credentials(HTTP_X_API_KEY=raw_key)
        return api_key

    def _body(self, **overrides) -> dict:
        return {"asset_id": self.asset.id, "description": DESCRIPTION, "context": {"surah": 2, "ayah": 255}} | overrides

    # --- success --------------------------------------------------------------

    def test_create_public_issue_report_where_app_reports_an_open_asset_should_file_it_from_the_app(self):
        # Arrange
        api_key = self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(contact_email="Listener@Example.com"), format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        data = response.json()
        self.assertTrue(data["created"])
        self.assertEqual("pending", data["status"])
        self.assertEqual("open-recitation", data["asset_slug"])
        self.assertEqual({"surah": 2, "ayah": 255}, data["context"])
        report = ContentIssueReport.objects.get(pk=data["id"])
        self.assertIsNone(report.reporter_id)
        self.assertEqual(UsageApp.objects.get(api_key=api_key), report.source_app)
        self.assertEqual("listener@example.com", report.contact_email)
        self.assertEqual(self.asset, report.asset)

    def test_create_public_issue_report_where_asset_is_named_by_slug_should_file_it(self):
        # Arrange
        self._authenticate_with_api_key()
        body = self._body(asset_slug="open-recitation")
        del body["asset_id"]

        # Act
        response = self.client.post(URL, body, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        self.assertEqual(self.asset.id, response.json()["asset_id"])

    def test_create_public_issue_report_where_same_report_is_resent_should_return_the_first_one(self):
        # Arrange
        self._authenticate_with_api_key()
        first = self.client.post(URL, self._body(), format="json")

        # Act
        resent = self.client.post(URL, self._body(description=f"  <b>{DESCRIPTION}</b> "), format="json")

        # Assert
        self.assertEqual(201, first.status_code, first.content)
        self.assertEqual(200, resent.status_code, resent.content)
        self.assertFalse(resent.json()["created"])
        self.assertEqual(first.json()["id"], resent.json()["id"])
        self.assertEqual(1, ContentIssueReport.objects.count())

    def test_create_public_issue_report_where_same_text_comes_from_another_user_address_should_file_a_new_one(self):
        # Arrange
        self._authenticate_with_api_key()
        self.client.post(URL, self._body(contact_email="one@example.com"), format="json")

        # Act
        response = self.client.post(URL, self._body(contact_email="two@example.com"), format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        self.assertEqual(2, ContentIssueReport.objects.count())

    def test_create_public_issue_report_where_earlier_report_was_handled_should_file_a_new_one(self):
        # Arrange
        self._authenticate_with_api_key()
        first = self.client.post(URL, self._body(), format="json")
        ContentIssueReport.objects.filter(pk=first.json()["id"]).update(status="resolved")

        # Act
        response = self.client.post(URL, self._body(), format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        self.assertNotEqual(first.json()["id"], response.json()["id"])

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_create_public_issue_report_where_restricted_asset_has_an_approved_grant_should_file_it(self):
        # Arrange
        restricted = self._asset("restricted", is_open_access=False)
        request = baker.make(
            AssetAccessRequest,
            developer_user=self.developer,
            asset=restricted,
            status=AssetAccessRequest.StatusChoice.APPROVED,
        )
        baker.make(AssetAccess, asset_access_request=request, user=self.developer, asset=restricted, expires_at=None)
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(asset_id=restricted.id), format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)

    # --- errors ---------------------------------------------------------------

    def test_create_public_issue_report_where_no_api_key_should_return_401(self):
        # Arrange — anonymous traffic is on in development settings

        # Act
        response = self.client.post(URL, self._body(), format="json")

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_required", response.json()["error_name"])
        self.assertFalse(ContentIssueReport.objects.exists())

    def test_create_public_issue_report_where_both_asset_id_and_slug_are_sent_should_return_400(self):
        # Arrange
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(asset_slug="open-recitation"), format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])

    def test_create_public_issue_report_where_contact_email_is_not_an_address_should_return_400(self):
        # Arrange
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(contact_email="not-an-address"), format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_contact_email", response.json()["error_name"])
        self.assertFalse(ContentIssueReport.objects.exists())

    def test_create_public_issue_report_where_asset_is_not_ready_should_return_404(self):
        # Arrange
        draft = self._asset("draft", status=StatusChoice.DRAFT)
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(asset_id=draft.id), format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_create_public_issue_report_where_restricted_asset_has_no_grant_should_return_403(self):
        # Arrange
        restricted = self._asset("restricted", is_open_access=False)
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(asset_id=restricted.id), format="json")

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("access_denied", response.json()["error_name"])

    def test_create_public_issue_report_where_context_is_missing_the_ayah_should_return_400(self):
        # Arrange
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(context={"surah": 2}), format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_issue_context", response.json()["error_name"])

    def test_create_public_issue_report_where_description_is_only_markup_should_return_400(self):
        # Arrange
        self._authenticate_with_api_key()

        # Act
        response = self.client.post(URL, self._body(description="<p>  </p><b>short</b>"), format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("description_too_short", response.json()["error_name"])

    # --- throttling -----------------------------------------------------------

    def test_create_public_issue_report_where_one_end_user_exceeds_their_budget_should_return_429(self):
        # Arrange
        self._authenticate_with_api_key()
        throttle = _route_throttle(PublicIssueReportEndUserRateThrottle)
        with patch.object(throttle, "num_requests", 2), patch.object(throttle, "duration", 3600):
            for index in range(2):
                self.client.post(URL, self._body(description=f"{DESCRIPTION} ({index})"), format="json")

            # Act
            same_user = self.client.post(URL, self._body(), format="json")
            other_user = self.client.post(URL, self._body(), format="json", headers={"x-external-user-id": "user-2"})

        # Assert
        self.assertEqual(429, same_user.status_code, same_user.content)
        self.assertEqual("throttled", same_user.json()["error_name"])
        self.assertEqual(201, other_user.status_code, other_user.content)

    def test_create_public_issue_report_where_app_exceeds_its_budget_should_return_429_for_every_user(self):
        # Arrange
        self._authenticate_with_api_key()
        throttle = _route_throttle(PublicIssueReportAppRateThrottle)
        with patch.object(throttle, "num_requests", 2), patch.object(throttle, "duration", 3600):
            for index in range(2):
                self.client.post(
                    URL,
                    self._body(description=f"{DESCRIPTION} ({index})"),
                    format="json",
                    headers={"x-external-user-id": f"u{index}"},
                )

            # Act
            response = self.client.post(URL, self._body(), format="json", headers={"x-external-user-id": "u-new"})

        # Assert
        self.assertEqual(429, response.status_code, response.content)
        self.assertEqual("throttled", response.json()["error_name"])
