from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.utils import timezone
from freezegun import freeze_time
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetVersion,
    Qiraah,
    RecitationQuality,
    Reciter,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.repositories.asset_content import AssetContentRepository
from apps.content.repositories.recitation_version import RecitationVersionRepository
from apps.content.services.asset_version_notifier import AssetVersionNotifier
from apps.core.services.email import email_service
from apps.core.tests.base import BaseTestCase
from apps.usage_tracking.models import TrafficDaily, TrafficHourly, TrafficKind
from apps.usage_tracking.services.usage_apps import app_for_key
from apps.users.models import APIKey, LanguageChoice, User


class TestAssetVersionNotifier(BaseTestCase):
    def test_notify_new_version_with_subscribers_should_send_email(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Test Asset",
            category="mushaf",
            status=StatusChoice.READY,
            reciter=None,
            riwayah=None,
            qiraah=None,
        )
        user = baker.make(User, email="subscriber@example.com", preferred_language=LanguageChoice.ENGLISH)
        request = baker.make(AssetAccessRequest, developer_user=user, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=asset, effective_license="CC0")
        baker.make(AssetVersion, asset=asset, name="1.0.0")  # prior version so this is an update
        version = baker.make(AssetVersion, asset=asset, name="2.0.0", summary="Major update")

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertGreaterEqual(len(mail.outbox), 1)
        recipients = [email for m in mail.outbox for email in m.to]
        self.assertIn("subscriber@example.com", recipients)
        found = any("New Update for Test Asset" in m.subject for m in mail.outbox)
        self.assertTrue(found)

    def test_notify_new_version_where_asset_is_draft_should_not_send_email(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Test Asset",
            category="mushaf",
            status=StatusChoice.DRAFT,
            reciter=None,
            riwayah=None,
            qiraah=None,
        )
        user = baker.make(User, email="subscriber@example.com")
        request = baker.make(AssetAccessRequest, developer_user=user, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=asset, effective_license="CC0")
        baker.make(AssetVersion, asset=asset, name="1.0.0")
        version = baker.make(AssetVersion, asset=asset, name="2.0.0")

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert — consumers can't see a draft asset, so they aren't told about it
        self.assertEqual(len(mail.outbox), 0)

    def test_notify_new_version_without_subscribers_should_not_send_email(self):
        # Arrange
        asset = baker.make(Asset, category="mushaf", reciter=None, riwayah=None, qiraah=None)
        baker.make(AssetVersion, asset=asset, name="1.0.0")  # prior version
        version = baker.make(AssetVersion, asset=asset, name="2.0.0")

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual(len(mail.outbox), 0)

    def test_notify_first_version_should_not_send_email(self):
        # Arrange — no prior versions exist; this is the initial publish
        asset = baker.make(Asset, name="Test Asset", category="mushaf", reciter=None, riwayah=None, qiraah=None)
        user = baker.make(User, email="subscriber@example.com")
        request = baker.make(AssetAccessRequest, developer_user=user, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=asset, effective_license="CC0")
        version = baker.make(AssetVersion, asset=asset, name="1.0.0")

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual(len(mail.outbox), 0)

    def test_notify_new_version_with_invalid_id_should_skip_gracefully(self):
        # Act — no exception expected
        AssetVersionNotifier().notify_new_version(asset_version_id=999999)

        # Assert
        self.assertEqual(len(mail.outbox), 0)

    def test_notify_new_version_where_recitation_version_should_name_its_quality(self):
        # Arrange
        from apps.content.models import Qiraah, RecitationQuality, Reciter

        asset = baker.make(
            Asset,
            name="Recitation",
            category="recitation",
            status=StatusChoice.READY,
            reciter=baker.make(Reciter, name="Notifier Reciter", slug="notifier-reciter"),
            qiraah=baker.make(Qiraah, name="Notifier Qiraah"),
            riwayah=None,
        )
        quality = RecitationQuality.objects.create(asset=asset, name="With echo", name_en="With echo")
        user = baker.make(User, email="listener@example.com", preferred_language=LanguageChoice.ENGLISH)
        request = baker.make(AssetAccessRequest, developer_user=user, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=asset, effective_license="CC0")
        baker.make(AssetVersion, asset=asset, name="1.0", recitation_quality=quality)
        version = baker.make(AssetVersion, asset=asset, name="1.1", recitation_quality=quality, summary="Fixed cuts")

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        bodies = " ".join(m.body + " ".join(str(a[0]) for a in getattr(m, "alternatives", [])) for m in mail.outbox)
        self.assertIn("1.1 (With echo)", bodies)


class TestAssetVersionNotifierAppUsers(BaseTestCase):
    def _asset(self, is_open_access=True) -> Asset:
        return baker.make(
            Asset,
            name="Open Asset",
            category="mushaf",
            status=StatusChoice.READY,
            is_open_access=is_open_access,
            reciter=None,
            riwayah=None,
            qiraah=None,
        )

    def _used_by(self, user, asset, daily=True, kind=TrafficKind.API_CALL) -> None:
        api_key, _raw = APIKey.objects.create_key(name="App", user=user)
        app = app_for_key(api_key)
        dims = {"app_id": app.id, "asset_id": asset.pk, "kind": kind, "country": "QA"}
        dims |= {"channel": "app_identified", "platform": "server", "requests": 1}
        if daily:
            TrafficDaily.objects.create(day=date.today() - timedelta(days=30), **dims)
        else:
            TrafficHourly.objects.create(hour=timezone.now().replace(minute=0, second=0, microsecond=0), **dims)

    def _new_version(self, asset, publish=True) -> AssetVersion:
        rendition = asset.get_or_create_source_language()
        old = baker.make(
            AssetVersion,
            asset=asset,
            asset_language=rendition,
            name="1.0.0",
            state=VersionStateChoice.PUBLISHED,
            file_url="versions/export.csv",
        )
        AssetContentRepository().set_published_version(rendition, old)
        version = baker.make(
            AssetVersion,
            asset=asset,
            asset_language=rendition,
            name="2.0.0",
            state=VersionStateChoice.PUBLISHED,
            file_url="versions/export.csv",
        )
        if publish:
            AssetContentRepository().set_published_version(rendition, version)
        return version

    def test_notify_new_version_where_open_asset_used_by_an_app_should_email_its_owner(self):
        # Arrange
        asset = self._asset()
        self._used_by(baker.make(User, email="old-user@example.com", preferred_language=LanguageChoice.ENGLISH), asset)
        self._used_by(
            baker.make(User, email="new-user@example.com", preferred_language=LanguageChoice.ENGLISH),
            asset,
            daily=False,
        )
        version = self._new_version(asset)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual(["new-user@example.com", "old-user@example.com"], sorted(m.to[0] for m in mail.outbox))
        self.assertIn("one of your apps uses this asset", mail.outbox[0].body)

    def test_notify_new_version_where_version_no_longer_served_should_not_email_app_owners(self):
        # Arrange: the job runs after the publisher went back to 1.0.0
        asset = self._asset()
        self._used_by(baker.make(User, email="user@example.com", preferred_language=LanguageChoice.ENGLISH), asset)
        version = self._new_version(asset, publish=False)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([], mail.outbox)

    def test_notify_new_version_where_open_asset_only_downloaded_with_app_tag_should_not_email(self):
        # Arrange
        asset = self._asset()
        self._used_by(baker.make(User, email="file@example.com"), asset, kind=TrafficKind.VERSION_FILE)
        self._used_by(baker.make(User, email="audio@example.com"), asset, daily=False, kind=TrafficKind.AUDIO_SURAH)
        version = self._new_version(asset)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([], mail.outbox)

    def test_notify_new_version_where_recitation_has_a_later_quality_should_email_app_owners(self):
        # Arrange: the source quality's update is announced after a generated copy published later
        asset = baker.make(
            Asset,
            name="Open Recitation",
            category="recitation",
            status=StatusChoice.READY,
            is_open_access=True,
            reciter=baker.make(Reciter, name="Notifier Reciter", slug="notifier-reciter-2"),
            qiraah=baker.make(Qiraah, name="Notifier Qiraah 2"),
            riwayah=None,
        )
        asset.get_or_create_source_language()
        source = RecitationQuality.objects.get(asset=asset, is_default=True)
        copy = RecitationQuality.objects.create(asset=asset, name="64 kbps", name_en="64 kbps", generated_from=source)
        repo = RecitationVersionRepository()
        with freeze_time(timezone.now() - timedelta(hours=2)):
            old = AssetVersion.objects.create(
                asset=asset, recitation_quality=source, name="1.0", state=VersionStateChoice.PUBLISHED
            )
            repo.set_published_version(source, old, reason="")
        with freeze_time(timezone.now() - timedelta(hours=1)):
            version = AssetVersion.objects.create(
                asset=asset, recitation_quality=source, name="1.1", state=VersionStateChoice.PUBLISHED
            )
            repo.set_published_version(source, version, reason="")
        copied = AssetVersion.objects.create(
            asset=asset, recitation_quality=copy, name="1.1", state=VersionStateChoice.PUBLISHED
        )
        repo.set_published_version(copy, copied, reason="")
        self._used_by(baker.make(User, email="listener@example.com", preferred_language=LanguageChoice.ENGLISH), asset)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual(["listener@example.com"], [m.to[0] for m in mail.outbox])

    def test_notify_new_version_where_grant_expired_should_not_email_holder(self):
        # Arrange
        asset = self._asset(is_open_access=False)
        expired = baker.make(User, email="expired@example.com", preferred_language=LanguageChoice.ENGLISH)
        live = baker.make(User, email="live@example.com", preferred_language=LanguageChoice.ENGLISH)
        expiring = baker.make(User, email="expiring@example.com", preferred_language=LanguageChoice.ENGLISH)
        for user, expires_at in (
            (expired, timezone.now() - timedelta(days=1)),
            (live, None),
            (expiring, timezone.now() + timedelta(days=1)),
        ):
            request = baker.make(AssetAccessRequest, developer_user=user, asset=asset, status="approved")
            baker.make(
                AssetAccess,
                asset_access_request=request,
                user=user,
                asset=asset,
                effective_license="CC0",
                expires_at=expires_at,
            )
        version = self._new_version(asset)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([["expiring@example.com"], ["live@example.com"]], [m.to for m in mail.outbox])

    def test_notify_new_version_where_holder_send_fails_should_still_email_app_owners(self):
        # Arrange
        asset = self._asset()
        holder = baker.make(User, email="holder@example.com", preferred_language=LanguageChoice.ENGLISH)
        request = baker.make(AssetAccessRequest, developer_user=holder, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=holder, asset=asset, effective_license="CC0")
        self._used_by(baker.make(User, email="user@example.com", preferred_language=LanguageChoice.ENGLISH), asset)
        version = self._new_version(asset)
        sent = []

        def send_email(**kwargs):
            if kwargs["recipients"] == ["holder@example.com"]:
                raise ConnectionError("mail server down")
            sent.append(kwargs["recipients"])

        # Act
        with (
            patch.object(email_service, "send_email", side_effect=send_email),
            self.assertRaises(ConnectionError),
        ):
            AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([["user@example.com"]], sent)

    def test_notify_new_version_where_asset_restricted_before_sending_should_not_email_app_owners(self):
        # Arrange: the publisher restricts the asset while the worker is sending
        asset = self._asset()
        holder = baker.make(User, email="holder@example.com", preferred_language=LanguageChoice.ENGLISH)
        request = baker.make(AssetAccessRequest, developer_user=holder, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=holder, asset=asset, effective_license="CC0")
        self._used_by(baker.make(User, email="user@example.com", preferred_language=LanguageChoice.ENGLISH), asset)
        version = self._new_version(asset)
        send = email_service.send_email

        def restrict_then_send(**kwargs):
            Asset.objects.filter(pk=asset.pk).update(is_open_access=False)
            return send(**kwargs)

        # Act
        with patch.object(email_service, "send_email", side_effect=restrict_then_send):
            AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([["holder@example.com"]], [m.to for m in mail.outbox])

    def _open_recitation_with_holder_and_user(self, slug: str) -> tuple[Asset, RecitationQuality, AssetVersion]:
        asset = baker.make(
            Asset,
            name="Open Recitation",
            category="recitation",
            status=StatusChoice.READY,
            is_open_access=True,
            reciter=baker.make(Reciter, name=f"Reciter {slug}", slug=slug),
            qiraah=baker.make(Qiraah, name=f"Qiraah {slug}"),
            riwayah=None,
        )
        asset.get_or_create_source_language()
        quality = RecitationQuality.objects.get(asset=asset, is_default=True)
        repo = RecitationVersionRepository()
        with freeze_time(timezone.now() - timedelta(hours=1)):
            old = AssetVersion.objects.create(
                asset=asset, recitation_quality=quality, name="1.0", state=VersionStateChoice.PUBLISHED
            )
            repo.set_published_version(quality, old, reason="")
        version = AssetVersion.objects.create(
            asset=asset, recitation_quality=quality, name="1.1", state=VersionStateChoice.PUBLISHED
        )
        repo.set_published_version(quality, version, reason="")
        holder = baker.make(User, email="holder@example.com", preferred_language=LanguageChoice.ENGLISH)
        request = baker.make(AssetAccessRequest, developer_user=holder, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=holder, asset=asset, effective_license="CC0")
        self._used_by(baker.make(User, email="user@example.com", preferred_language=LanguageChoice.ENGLISH), asset)
        return asset, quality, version

    def test_notify_new_version_where_recitation_quality_withdrawn_before_sending_should_not_email_app_owners(self):
        # Arrange: the publisher unpublishes the quality while the worker is sending to holders
        _asset, quality, version = self._open_recitation_with_holder_and_user("notifier-reciter-3")
        send = email_service.send_email

        def withdraw_then_send(**kwargs):
            RecitationQuality.objects.filter(pk=quality.pk).update(published_version=None)
            return send(**kwargs)

        # Act
        with patch.object(email_service, "send_email", side_effect=withdraw_then_send):
            AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([["holder@example.com"]], [m.to for m in mail.outbox])

    def test_notify_new_version_where_recitation_made_draft_before_sending_should_not_email_app_owners(self):
        # Arrange: the publisher sets the asset back to draft while the worker is sending to holders
        asset, _quality, version = self._open_recitation_with_holder_and_user("notifier-reciter-4")
        send = email_service.send_email

        def hide_then_send(**kwargs):
            Asset.objects.filter(pk=asset.pk).update(status=StatusChoice.DRAFT)
            return send(**kwargs)

        # Act
        with patch.object(email_service, "send_email", side_effect=hide_then_send):
            AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([["holder@example.com"]], [m.to for m in mail.outbox])

    def test_notify_new_version_where_restricted_asset_used_without_grant_should_not_email(self):
        # Arrange
        asset = self._asset(is_open_access=False)
        self._used_by(baker.make(User, email="revoked@example.com", preferred_language=LanguageChoice.ENGLISH), asset)
        version = self._new_version(asset)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual([], mail.outbox)

    def test_notify_new_version_where_holder_also_used_it_should_email_once_as_holder(self):
        # Arrange
        asset = self._asset()
        user = baker.make(User, email="both@example.com", preferred_language=LanguageChoice.ENGLISH)
        request = baker.make(AssetAccessRequest, developer_user=user, asset=asset, status="approved")
        baker.make(AssetAccess, asset_access_request=request, user=user, asset=asset, effective_license="CC0")
        self._used_by(user, asset)
        version = self._new_version(asset)

        # Act
        AssetVersionNotifier().notify_new_version(version.pk)

        # Assert
        self.assertEqual(["both@example.com"], [m.to[0] for m in mail.outbox])
        self.assertIn("you have access to this asset", mail.outbox[0].body)
