from datetime import date, datetime, timedelta

from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetVersion,
    CategoryChoice,
    ContentIssueReport,
    ContentIssueReportComment,
    LicenseChoice,
    Qiraah,
    RecitationQuality,
    Reciter,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.repositories.asset_content import AssetContentRepository
from apps.content.repositories.recitation_version import RecitationVersionRepository
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.usage_tracking.models import (
    TrafficDaily,
    TrafficEvent,
    TrafficHourly,
    TrafficKind,
    TrafficStatusClass,
    UsageApp,
)
from apps.usage_tracking.services.usage_apps import app_for_key
from apps.users.models import APIKey, Developer, User

URL = "/cms-api/developers/dashboard/"
AccessStatus = AssetAccessRequest.StatusChoice
ReportStatus = ContentIssueReport.StatusChoice

# 3 session/user lookups + 14 dashboard queries (summary, keys, recent access, install names, updated grants,
# assets the apps used, 3 served-version lookups, rejections, report replies, recent reports,
# failed requests) + which used assets are open, for a user whose apps used assets, with a mix
# of served-version categories.
EXPECTED_QUERIES = 18


class DeveloperDashboardTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Test Publisher")
        self.user = baker.make(User, email="dev@example.com")
        self.other = baker.make(User, email="other@example.com")
        self._event_seq = 0
        cache.clear()  # the failed-requests block is cached per user

    # -- fixtures -------------------------------------------------------------------------

    def _asset(self, category=CategoryChoice.RECITATION, **kwargs) -> Asset:
        if category == CategoryChoice.RECITATION:
            kwargs.setdefault("reciter", baker.make(Reciter))
            kwargs.setdefault("qiraah", baker.make(Qiraah))
        return baker.make(
            Asset,
            publisher=self.publisher,
            category=category,
            status=StatusChoice.READY,
            license=LicenseChoice.CC_BY_SA,
            language="ar",
            **kwargs,
        )

    def _request(self, user=None, asset=None, status=AccessStatus.PENDING, created_at=None, **kwargs):
        access_request = baker.make(
            AssetAccessRequest,
            developer_user=user or self.user,
            asset=asset or self._asset(),
            status=status,
            developer_access_reason="Research",
            intended_use=AssetAccessRequest.IntendedUseChoice.NON_COMMERCIAL,
            **kwargs,
        )
        if created_at is not None:
            AssetAccessRequest.objects.filter(pk=access_request.pk).update(created_at=created_at)
            access_request.refresh_from_db()
        return access_request

    def _grant(self, access_request, granted_at=None, **kwargs) -> AssetAccess:
        grant = baker.make(
            AssetAccess,
            asset_access_request=access_request,
            user=access_request.developer_user,
            asset=access_request.asset,
            effective_license=LicenseChoice.CC_BY_SA,
            **kwargs,
        )
        if granted_at is not None:
            AssetAccess.objects.filter(pk=grant.pk).update(granted_at=granted_at)
            grant.refresh_from_db()
        return grant

    def _held(self, user=None, asset=None, granted_at=None) -> AssetAccess:
        access_request = self._request(
            user=user, asset=asset, status=AccessStatus.APPROVED, approved_at=granted_at or timezone.now()
        )
        return self._grant(access_request, granted_at)

    def _publish(self, asset: Asset, published_at, name="2.0") -> AssetVersion:
        """Publish a version of ``asset`` at ``published_at`` the way the portal does."""
        with freeze_time(published_at):
            if asset.category == CategoryChoice.RECITATION:
                quality = RecitationQuality.objects.get(asset=asset, is_default=True)
                version = AssetVersion.objects.create(
                    asset=asset, recitation_quality=quality, name=name, state=VersionStateChoice.PUBLISHED
                )
                RecitationVersionRepository().set_published_version(quality, version, reason="")
                # The JSON export apps download, as the sync writes it: named after the quality, never published.
                AssetVersion.objects.get_or_create(
                    asset=asset, name=quality.slug, defaults={"file_url": "versions/export.json"}
                )
                return version
            version = baker.make(
                AssetVersion,
                asset=asset,
                asset_language=asset.get_or_create_source_language(),
                state=VersionStateChoice.PUBLISHED,
                name=name,
                file_url="versions/export.csv",
            )
            AssetContentRepository().set_published_version(version.asset_language, version)
            return version

    def _report(self, user=None, status=ReportStatus.PENDING) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=user or self.user, asset=self._asset(), description="The ayah audio is cut short.", status=status
        )

    def _comment(self, report, author, at=None) -> ContentIssueReportComment:
        comment = ContentIssueReportComment.objects.create(report=report, author=author, body="A note")
        if at is not None:
            ContentIssueReportComment.objects.filter(pk=comment.pk).update(created_at=at)
        return comment

    def _key(self, name="App", user=None, **kwargs) -> tuple[APIKey, UsageApp]:
        api_key, _raw = APIKey.objects.create_key(name=name, user=user or self.user, **kwargs)
        return api_key, app_for_key(api_key)

    def _event(
        self,
        app_id,
        status_class=TrafficStatusClass.CLIENT_ERROR,
        endpoint="/assets/",
        at=None,
        kind=TrafficKind.API_CALL,
        **kwargs,
    ):
        self._event_seq += 1
        return TrafficEvent.objects.create(
            ray_id=f"test-{self._event_seq}",
            occurred_at=at or timezone.now() - timedelta(hours=1),
            app_id=app_id,
            kind=kind,
            endpoint=endpoint,
            status_class=status_class,
            country="QA",
            channel="app_identified",
            platform="server",
            listener_id="listener",
            ua_family="other",
            **kwargs,
        )

    def _daily(self, app_id, kind=TrafficKind.API_CALL) -> TrafficDaily:
        return TrafficDaily.objects.create(
            app_id=app_id, kind=kind, day=date.today(), country="QA", channel="app_identified", platform="server"
        )

    def _used(self, app_id, asset, at, kind=TrafficKind.CLI_INSTALL) -> TrafficHourly:
        return TrafficHourly.objects.create(
            app_id=app_id,
            asset_id=asset.pk,
            kind=kind,
            hour=at.replace(minute=0, second=0, microsecond=0),
            country="QA",
            channel="app_identified",
            platform="server",
            requests=1,
        )

    def _get(self) -> dict:
        self.authenticate_user(self.user)
        response = self.client.get(URL)
        self.assertEqual(200, response.status_code, response.content)
        return response.json()

    def _assert_same_time(self, expected, rendered: str) -> None:
        # The API renders milliseconds.
        self.assertAlmostEqual(expected, datetime.fromisoformat(rendered), delta=timedelta(milliseconds=1))

    @staticmethod
    def _of_type(body: dict, item_type: str) -> list[dict]:
        return [item for item in body["attention"] if item["type"] == item_type]

    # -- tests ----------------------------------------------------------------------------

    def test_developer_dashboard_where_new_user_should_return_zeros_and_empty_lists(self):
        # Arrange
        self._held(user=self.other)
        self._key(user=self.other)

        # Act
        body = self._get()

        # Assert
        self.assertEqual(
            {"assets_with_access": 0, "pending_requests": 0, "open_reports": 0, "active_keys": 0}, body["counts"]
        )
        self.assertEqual(
            {
                "profile_completed": False,
                "has_api_key": False,
                "has_access": False,
                "made_api_call": False,
                "installed_with_cli": False,
            },
            body["checklist"],
        )
        self.assertEqual([], body["attention"])
        self.assertEqual([], body["recent_access"])
        self.assertEqual([], body["recent_reports"])
        self.assertEqual([], body["keys"])
        self.assertEqual({"total": 0, "top": []}, body["failed_requests"])

    def test_developer_dashboard_where_user_has_no_apps_should_not_read_traffic_events(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(URL)

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertFalse(any("usage_tracking_trafficevent" in q["sql"] for q in queries.captured_queries))

    def test_developer_dashboard_where_anonymous_should_return_401(self):
        # Arrange
        self.authenticate_user(None)

        # Act
        response = self.client.get(URL)

        # Assert
        self.assertEqual(401, response.status_code)

    def test_developer_dashboard_where_user_has_data_should_count_only_own_active_rows(self):
        # Arrange
        self._held()
        self._held()
        self._grant(self._request(status=AccessStatus.APPROVED), expires_at=timezone.now() - timedelta(days=1))
        self._request(status=AccessStatus.PENDING)
        self._request(status=AccessStatus.REJECTED)
        self._request(user=self.other, status=AccessStatus.PENDING)
        self._report(status=ReportStatus.PENDING)
        self._report(status=ReportStatus.UNDER_REVIEW)
        self._report(status=ReportStatus.RESOLVED)
        self._report(user=self.other)
        self._key("live")
        self._key("future", expiry_date=timezone.now() + timedelta(days=60))
        self._key("expired", expiry_date=timezone.now() - timedelta(days=1))
        self._key("revoked", revoked=True)
        self._key(user=self.other)

        # Act
        body = self._get()

        # Assert
        self.assertEqual(
            {"assets_with_access": 2, "pending_requests": 1, "open_reports": 2, "active_keys": 2}, body["counts"]
        )
        self.assertEqual({"live", "future", "expired", "revoked"}, {key["name"] for key in body["keys"]})

    def test_developer_dashboard_where_each_step_is_done_should_flip_checklist(self):
        # Arrange
        Developer.objects.create(
            user=self.user, bio="b", project_summary="p", project_url="https://example.com", job_title="j"
        )
        _key, app = self._key()
        self._request(status=AccessStatus.APPROVED)
        self._daily(app.id, TrafficKind.API_CALL)
        self._daily(app.id, TrafficKind.CLI_UPDATE)

        # Act
        body = self._get()

        # Assert
        self.assertEqual(
            {
                "profile_completed": True,
                "has_api_key": True,
                "has_access": True,
                "made_api_call": True,
                "installed_with_cli": True,
            },
            body["checklist"],
        )

    def test_developer_dashboard_where_traffic_is_other_kinds_or_other_users_should_keep_usage_steps_false(self):
        # Arrange
        Developer.objects.create(user=self.user)  # incomplete profile
        _key, app = self._key()
        _other_key, other_app = self._key(user=self.other)
        self._daily(app.id, TrafficKind.VERSION_FILE)
        self._daily(other_app.id, TrafficKind.API_CALL)
        self._daily(other_app.id, TrafficKind.CLI_INSTALL)
        self._request(status=AccessStatus.PENDING)

        # Act
        body = self._get()

        # Assert
        checklist = body["checklist"]
        self.assertFalse(checklist["profile_completed"])
        self.assertTrue(checklist["has_api_key"])
        self.assertFalse(checklist["has_access"])
        self.assertFalse(checklist["made_api_call"])
        self.assertFalse(checklist["installed_with_cli"])

    def test_developer_dashboard_where_recently_rejected_should_list_access_rejected_with_reason(self):
        # Arrange
        rejected_at = timezone.now() - timedelta(days=3)
        access_request = self._request(
            status=AccessStatus.REJECTED, rejection_reason="Commercial use is not allowed", rejected_at=rejected_at
        )
        self._request(status=AccessStatus.REJECTED, rejected_at=timezone.now() - timedelta(days=31))
        self._request(user=self.other, status=AccessStatus.REJECTED, rejected_at=rejected_at)

        # Act
        body = self._get()

        # Assert
        items = self._of_type(body, "access_rejected")
        self.assertEqual(1, len(items))
        self.assertEqual({"id": access_request.asset_id, "name": access_request.asset.name}, items[0]["asset"])
        self.assertEqual("Commercial use is not allowed", items[0]["rejection_reason"])
        self._assert_same_time(rejected_at, items[0]["created_at"])

    def test_developer_dashboard_where_later_request_for_same_asset_should_clear_access_rejected(self):
        # Arrange
        asset = self._asset()
        self._request(
            asset=asset,
            status=AccessStatus.REJECTED,
            rejected_at=timezone.now() - timedelta(days=3),
            created_at=timezone.now() - timedelta(days=4),
        )
        self._request(asset=asset, status=AccessStatus.PENDING)

        # Act
        body = self._get()

        # Assert
        self.assertEqual([], self._of_type(body, "access_rejected"))

    def test_developer_dashboard_where_publisher_replied_last_should_list_report_reply(self):
        # Arrange
        publisher_user = baker.make(User)
        waiting = self._report(status=ReportStatus.UNDER_REVIEW)
        self._comment(waiting, self.user, at=timezone.now() - timedelta(hours=2))
        self._comment(waiting, publisher_user, at=timezone.now() - timedelta(hours=1))
        answered = self._report()
        self._comment(answered, publisher_user, at=timezone.now() - timedelta(hours=2))
        self._comment(answered, self.user, at=timezone.now() - timedelta(hours=1))
        closed = self._report(status=ReportStatus.RESOLVED)
        self._comment(closed, publisher_user)
        self._report()  # no comments yet

        # Act
        body = self._get()

        # Assert
        items = self._of_type(body, "report_reply")
        self.assertEqual([waiting.id], [item["report_id"] for item in items])
        self.assertEqual({"id": waiting.asset_id, "name": waiting.asset.name}, items[0]["asset"])
        awaiting = {report["id"]: report["awaiting_reply"] for report in body["recent_reports"]}
        self.assertTrue(awaiting[waiting.id])
        self.assertFalse(awaiting[answered.id])

    def test_developer_dashboard_where_keys_expire_should_list_expiring_and_expired(self):
        # Arrange
        now = timezone.now()
        expiring, _app = self._key("soon", expiry_date=now + timedelta(days=5))
        expired, _app = self._key("gone", expiry_date=now - timedelta(days=1))
        self._key("later", expiry_date=now + timedelta(days=20))
        self._key("revoked", expiry_date=now - timedelta(days=1), revoked=True)
        self._key("forever")

        # Act
        body = self._get()

        # Assert
        expiring_items = self._of_type(body, "key_expiring")
        expired_items = self._of_type(body, "key_expired")
        self.assertEqual([{"id": expiring.id, "name": "soon"}], [item["key"] for item in expiring_items])
        self.assertEqual([{"id": expired.id, "name": "gone"}], [item["key"] for item in expired_items])
        self._assert_same_time(expiring.expiry_date, expiring_items[0]["expires_at"])
        self._assert_same_time(expired.expiry_date, expired_items[0]["created_at"])

    def test_developer_dashboard_where_held_asset_has_new_version_should_list_asset_updated(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        updated = self._held(asset=self._asset(category=CategoryChoice.MUSHAF), granted_at=granted_at)
        published_at = timezone.now() - timedelta(days=2)
        self._publish(updated.asset, published_at, name="3.1")
        stale = self._held(asset=self._asset(category=CategoryChoice.MUSHAF), granted_at=granted_at)
        self._publish(stale.asset, granted_at - timedelta(days=1))
        old_news = self._held(asset=self._asset(), granted_at=timezone.now() - timedelta(days=90))
        self._publish(old_news.asset, timezone.now() - timedelta(days=40))

        # Act
        body = self._get()

        # Assert
        items = self._of_type(body, "asset_updated")
        self.assertEqual([{"id": updated.asset_id, "name": updated.asset.name}], [item["asset"] for item in items])
        self.assertEqual("3.1", items[0]["version_name"])
        self._assert_same_time(published_at, items[0]["created_at"])

    def test_developer_dashboard_where_held_recitation_published_a_quality_version_should_list_asset_updated(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        held = self._held(asset=self._asset(category=CategoryChoice.RECITATION), granted_at=granted_at)
        self._publish(held.asset, granted_at - timedelta(days=1), name="1.0")
        published_at = timezone.now() - timedelta(days=3)
        self._publish(held.asset, published_at, name="1.1")

        # Act
        body = self._get()

        # Assert
        items = self._of_type(body, "asset_updated")
        self.assertEqual([held.asset_id], [item["asset"]["id"] for item in items])
        self.assertEqual("1.1", items[0]["version_name"])
        self._assert_same_time(published_at, items[0]["created_at"])

    def test_developer_dashboard_where_held_asset_not_ready_should_not_list_asset_updated(self):
        # Arrange
        granted_at = timezone.now() - timedelta(days=10)
        held = self._held(asset=self._asset(category=CategoryChoice.MUSHAF), granted_at=granted_at)
        self._publish(held.asset, timezone.now() - timedelta(days=2))
        Asset.objects.filter(pk=held.asset_id).update(status=StatusChoice.DRAFT)

        # Act
        body = self._get()

        # Assert
        self.assertEqual([], self._of_type(body, "asset_updated"))
        self.assertIsNone(body["recent_access"][0]["latest_version"])

    def test_developer_dashboard_where_used_open_asset_has_new_version_should_list_asset_updated(self):
        # Arrange
        _key, app = self._key()
        used = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
        self._used(app.id, used, timezone.now() - timedelta(days=10))
        published_at = timezone.now() - timedelta(days=2)
        self._publish(used, published_at, name="4.0")
        used_after = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
        self._publish(used_after, timezone.now() - timedelta(days=5))
        self._used(app.id, used_after, timezone.now() - timedelta(days=1))
        restricted = self._asset(category=CategoryChoice.MUSHAF, is_open_access=False)
        self._used(app.id, restricted, timezone.now() - timedelta(days=10))
        self._publish(restricted, published_at)
        _other_key, other_app = self._key(user=self.other)
        others = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
        self._used(other_app.id, others, timezone.now() - timedelta(days=10))
        self._publish(others, published_at)

        # Act
        body = self._get()

        # Assert
        items = self._of_type(body, "asset_updated")
        self.assertEqual([used.pk], [item["asset"]["id"] for item in items])
        self.assertEqual("4.0", items[0]["version_name"])
        self._assert_same_time(published_at, items[0]["created_at"])

    def test_developer_dashboard_where_open_asset_only_downloaded_with_app_tag_should_not_list_it(self):
        # Arrange: a file download names its app by a public tag, not by the app's key
        _key, app = self._key()
        asset = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
        self._used(app.id, asset, timezone.now() - timedelta(days=10), kind=TrafficKind.VERSION_FILE)
        self._publish(asset, timezone.now() - timedelta(days=2))

        # Act
        body = self._get()

        # Assert
        self.assertEqual([], self._of_type(body, "asset_updated"))

    def test_developer_dashboard_where_version_published_in_the_first_use_hour_should_not_list_it(self):
        # Arrange: the rollup only knows the hour, so the version may have been there at the first request
        _key, app = self._key()
        asset = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
        first_hour = (timezone.now() - timedelta(days=2)).replace(minute=0, second=0, microsecond=0)
        self._used(app.id, asset, first_hour)
        self._publish(asset, first_hour + timedelta(minutes=15))

        # Act
        body = self._get()

        # Assert
        self.assertEqual([], self._of_type(body, "asset_updated"))

    def test_developer_dashboard_where_open_asset_used_before_the_grant_should_count_from_first_use(self):
        # Arrange
        _key, app = self._key()
        asset = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
        self._used(app.id, asset, timezone.now() - timedelta(days=20))
        published_at = timezone.now() - timedelta(days=15)
        self._publish(asset, published_at)
        self._held(asset=asset, granted_at=timezone.now() - timedelta(days=10))

        # Act
        body = self._get()

        # Assert
        items = self._of_type(body, "asset_updated")
        self.assertEqual([asset.pk], [item["asset"]["id"] for item in items])

    def test_developer_dashboard_where_many_items_need_attention_should_return_ten_newest_first(self):
        # Arrange
        now = timezone.now()
        for days in range(12):
            self._request(status=AccessStatus.REJECTED, rejected_at=now - timedelta(days=days + 1))
        self._key("gone", expiry_date=now - timedelta(hours=1))

        # Act
        body = self._get()

        # Assert
        attention = body["attention"]
        self.assertEqual(10, len(attention))
        self.assertEqual("key_expired", attention[0]["type"])
        created = [item["created_at"] for item in attention]
        self.assertEqual(sorted(created, reverse=True), created)

    def test_developer_dashboard_where_requests_and_reports_grow_should_return_latest_five(self):
        # Arrange
        now = timezone.now()
        requests = [self._request(created_at=now - timedelta(minutes=i)) for i in range(7)]
        held = self._held(asset=self._asset(category=CategoryChoice.MUSHAF), granted_at=now - timedelta(days=5))
        self._publish(held.asset, now - timedelta(days=1), name="4.0")
        for _ in range(6):
            self._report()

        # Act
        body = self._get()

        # Assert
        self.assertEqual(
            [held.asset_access_request_id] + [r.id for r in requests[:4]], [r["id"] for r in body["recent_access"]]
        )
        self.assertEqual("4.0", body["recent_access"][0]["latest_version"]["name"])
        self.assertTrue(body["recent_access"][0]["updated_since_grant"])
        self.assertEqual(5, len(body["recent_reports"]))

    def test_developer_dashboard_where_apps_failed_should_summarise_last_seven_days(self):
        # Arrange
        now = timezone.now()
        _key, app = self._key()
        _other_key, other_app = self._key(user=self.other)
        self._event(app.id, endpoint="/assets/", at=now - timedelta(hours=3))
        latest = self._event(app.id, endpoint="/assets/", at=now - timedelta(hours=1))
        self._event(app.id, TrafficStatusClass.SERVER_ERROR, endpoint="/recitations/")
        self._event(app.id, endpoint="/assets/", at=now - timedelta(days=8))
        self._event(app.id, TrafficStatusClass.FULL, endpoint="/assets/")
        self._event(app.id, endpoint="/assets/", is_bot=True)
        self._event(app.id, endpoint="/media/file.zip", kind=TrafficKind.VERSION_FILE)  # app named by a public tag
        self._event(other_app.id, endpoint="/assets/")

        # Act
        body = self._get()

        # Assert
        failed = body["failed_requests"]
        self.assertEqual(3, failed["total"])
        self.assertEqual(
            [("/assets/", "client_error", 2), ("/recitations/", "server_error", 1)],
            [(row["endpoint"], row["status_class"], row["count"]) for row in failed["top"]],
        )
        self._assert_same_time(latest.occurred_at, failed["top"][0]["last_seen_at"])

    def test_developer_dashboard_where_loaded_again_within_five_minutes_should_not_read_traffic_events(self):
        # Arrange
        _key, app = self._key()
        self._event(app.id)
        first = self._get()
        self._event(app.id)

        # Act
        with CaptureQueriesContext(connection) as queries:
            second = self._get()

        # Assert
        self.assertEqual(1, first["failed_requests"]["total"])
        self.assertEqual(first["failed_requests"], second["failed_requests"])
        self.assertFalse(any("usage_tracking_trafficevent" in q["sql"] for q in queries.captured_queries))

    def test_developer_dashboard_where_cache_expired_should_read_traffic_events_again(self):
        # Arrange
        _key, app = self._key()
        self._event(app.id)
        self._get()
        self._event(app.id)

        # Act
        with freeze_time(timezone.now() + timedelta(minutes=6)):
            body = self._get()

        # Assert
        self.assertEqual(2, body["failed_requests"]["total"])

    def test_developer_dashboard_where_many_endpoints_failed_should_return_top_five(self):
        # Arrange
        _key, app = self._key()
        for i in range(7):
            for _ in range(i + 1):
                self._event(app.id, endpoint=f"/e{i}/")

        # Act
        body = self._get()

        # Assert
        failed = body["failed_requests"]
        self.assertEqual(28, failed["total"])
        self.assertEqual(["/e6/", "/e5/", "/e4/", "/e3/", "/e2/"], [row["endpoint"] for row in failed["top"]])

    def test_developer_dashboard_where_key_deleted_should_still_count_its_app_traffic(self):
        # Arrange
        api_key, app = self._key()
        self._event(app.id)
        self._daily(app.id)
        api_key.delete()

        # Act
        body = self._get()

        # Assert
        self.assertEqual(1, body["failed_requests"]["total"])
        self.assertTrue(body["checklist"]["made_api_call"])
        self.assertFalse(body["checklist"]["has_api_key"])

    @override_settings(ENABLE_API_KEY_AUTH=False)
    def test_developer_dashboard_where_api_key_auth_disabled_should_still_return_keys(self):
        # Arrange
        self._key("legacy")

        # Act
        body = self._get()

        # Assert
        self.assertEqual(["legacy"], [key["name"] for key in body["keys"]])
        self.assertIsNotNone(body["keys"][0]["app_slug"])

    def test_developer_dashboard_where_rows_grow_should_keep_query_count_constant(self):
        # Arrange
        now = timezone.now()
        categories = [CategoryChoice.RECITATION, CategoryChoice.MUSHAF, CategoryChoice.FONT]
        publisher_user = baker.make(User)

        def make_rows(factor: int) -> None:
            for i in range(3 * factor):
                held = self._held(asset=self._asset(category=categories[i % 3]), granted_at=now - timedelta(days=10))
                self._publish(held.asset, now - timedelta(days=1))
                self._request(status=AccessStatus.REJECTED, rejected_at=now - timedelta(days=2))
                self._request(status=AccessStatus.PENDING)
                report = self._report()
                self._comment(report, publisher_user)
            for i in range(2 * factor):
                _key, app = self._key(f"k{factor}-{i}", expiry_date=now + timedelta(days=3))
                self._event(app.id, endpoint=f"/e{i}/")
                self._daily(app.id)
                used = self._asset(category=CategoryChoice.MUSHAF, is_open_access=True)
                self._used(app.id, used, now - timedelta(days=5))
                self._publish(used, now - timedelta(days=1))

        self.authenticate_user(self.user)
        make_rows(1)
        with CaptureQueriesContext(connection) as small:
            small_response = self.client.get(URL)
        make_rows(2)
        cache.clear()  # read the grown traffic, not the first call's cached block

        # Act
        with CaptureQueriesContext(connection) as large:
            large_response = self.client.get(URL)

        # Assert
        self.assertEqual(3, small_response.json()["counts"]["assets_with_access"])
        self.assertEqual(9, large_response.json()["counts"]["assets_with_access"])
        self.assertEqual(6, len(large_response.json()["keys"]))
        self.assertEqual(EXPECTED_QUERIES, len(small), [q["sql"] for q in small.captured_queries])
        self.assertEqual(len(small), len(large))
