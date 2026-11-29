from datetime import timedelta

from django.core.files.base import ContentFile
from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetTemplateChoice,
    AssetVersion,
    AssetVersionEntry,
    CategoryChoice,
    StatusChoice,
    VersionStateChoice,
)
from apps.content.repositories.asset_content import AssetContentRepository
from apps.content.services.asset_content import AssetContentService
from apps.core.tests.base import BaseTestCase
from apps.quran.models import Ayah, Surah


class FileOnlyHeadDiffTests(BaseTestCase):
    """A legacy file-only head is diffed against its own file, not the earlier fold.

    ``first`` keeps full entries ("old ..."); the later ``legacy`` head is file-only
    with different text ("new ..."). Folding earlier versions for ``legacy`` would
    bring back ``first``'s text.
    """

    def setUp(self):
        super().setUp()
        surah = baker.make(Surah, id=1, name="الفاتحة", ayahs_count=3)
        self.ayahs = [baker.make(Ayah, id=i, surah=surah, number_in_surah=i, text=f"ayah {i}") for i in (1, 2, 3)]
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            status=StatusChoice.READY,
            language="ar",
            slug="file-only-head",
        )
        self.source = self.asset.get_or_create_source_language()
        self.column = self.asset.ensure_text_columns()[0]
        now = timezone.now()
        self.first = self._version("1.0", {1: "old 1:1", 2: "old 1:2"})
        self.legacy = self._version("1.1", {})
        self.legacy.file_url.save("legacy.csv", ContentFile(b"surah,ayah,text\n1,1,new 1:1\n1,2,new 1:2\n"), save=True)
        AssetVersion.objects.filter(pk=self.first.pk).update(created_at=now - timedelta(hours=2))
        AssetVersion.objects.filter(pk=self.legacy.pk).update(created_at=now - timedelta(hours=1))
        self.repo = AssetContentRepository()
        self.service = AssetContentService(self.repo)

    def _version(self, name: str, texts: dict[int, str], *, state=VersionStateChoice.PUBLISHED) -> AssetVersion:
        version = baker.make(AssetVersion, asset=self.asset, asset_language=self.source, name=name, state=state)
        for ayah_id, text in texts.items():
            AssetVersionEntry.objects.create(
                version=version, column=self.column, text=text, order=ayah_id, ayah_id=ayah_id
            )
        return version

    def _changes(self, version: AssetVersion) -> list[tuple[int, str, str, str]]:
        return sorted(version.changes.values_list("ayah_id", "change_type", "old_text", "new_text"))

    def test_publish_draft_where_head_is_file_only_should_diff_against_its_file(self):
        # Arrange
        draft = self._version("1.2", {1: "new 1:1", 2: "edited 1:2"}, state=VersionStateChoice.DRAFT)

        # Act
        self.repo.publish_draft(draft)

        # Assert
        self.assertEqual([(2, "modified", "new 1:2", "edited 1:2")], self._changes(draft))

    def test_get_pending_changes_where_head_is_file_only_should_diff_against_its_file(self):
        # Arrange
        draft = self._version("1.2", {1: "new 1:1", 2: "edited 1:2"}, state=VersionStateChoice.DRAFT)

        # Act
        changes = self.service.get_pending_changes(draft)

        # Assert
        self.assertEqual(
            [("modified", "new 1:2", "edited 1:2")],
            [(c["change_type"], c["old_text"], c["new_text"]) for c in changes],
        )

    def test_restore_version_where_head_is_file_only_should_diff_against_its_file(self):
        # Act
        restored = self.service.restore_version(self.asset.slug, CategoryChoice.TEXT, self.first.pk)

        # Assert
        self.assertEqual(
            [(1, "modified", "new 1:1", "old 1:1"), (2, "modified", "new 1:2", "old 1:2")],
            self._changes(restored),
        )

    def test_version_diff_where_version_is_file_only_should_diff_its_file(self):
        # Act
        changes = self.repo.version_diff(self.legacy)

        # Assert
        self.assertEqual(
            [("modified", "old 1:1", "new 1:1"), ("modified", "old 1:2", "new 1:2")],
            sorted((c["change_type"], c["old_text"], c["new_text"]) for c in changes),
        )

    def test_publish_draft_where_head_file_is_unreadable_should_diff_against_the_fold(self):
        # Arrange: an unparseable file falls back to the fold of earlier versions (Q100)
        self.legacy.file_url.save("legacy.csv", ContentFile(b"not,a,valid\nfile"), save=True)
        draft = self._version("1.2", {1: "old 1:1", 2: "edited 1:2"}, state=VersionStateChoice.DRAFT)

        # Act
        self.repo.publish_draft(draft)

        # Assert
        self.assertEqual([(2, "modified", "old 1:2", "edited 1:2")], self._changes(draft))
