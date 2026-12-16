from django.core import mail
from model_bakery import baker

from apps.content.models import Asset, AssetAccess, AssetAccessRequest, AssetVersion, StatusChoice
from apps.content.services.asset_version_notifier import AssetVersionNotifier
from apps.core.tests.base import BaseTestCase
from apps.users.models import LanguageChoice, User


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
