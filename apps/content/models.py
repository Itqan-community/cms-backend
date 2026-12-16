from collections.abc import Sequence
import logging
import re
from typing import Any

from django.conf import settings
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator, RegexValidator
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_countries.fields import CountryField
from simple_history.models import HistoricalRecords

from apps.content.unit_keys import UNIT_VALUE_FIELDS, unit_key_of
from apps.core.mixins.storage import DeleteFilesOnDeleteMixin
from apps.core.models import BaseModel
from apps.core.ninja_utils.errors import ItqanError
from apps.core.slugs import slugify_name
from apps.core.uploads import (
    upload_to_asset_files,
    upload_to_asset_preview_images,
    upload_to_asset_thumbnails,
    upload_to_recitation_ayah_audio,
    upload_to_recitation_surah_track_files,
    upload_to_recitation_track_waveform_peaks,
    upload_to_reciter_image,
)
from apps.mixins.recitations_helpers import get_mp3_duration_ms
from apps.publishers.models import Publisher
from apps.users.models import User

logger = logging.getLogger(__name__)


class LicenseChoice(models.TextChoices):
    CC0 = "CC0", _("Creative Commons Zero")
    CC_BY = "CC-BY", _("Creative Commons Attribution")
    CC_BY_SA = "CC-BY-SA", _("Creative Commons Attribution-ShareAlike")
    CC_BY_ND = "CC-BY-ND", _("Creative Commons Attribution-NoDerivs")
    CC_BY_NC = "CC-BY-NC", _("Creative Commons Attribution-NonCommercial")
    CC_BY_NC_SA = (
        "CC-BY-NC-SA",
        _("Creative Commons Attribution-NonCommercial-ShareAlike"),
    )
    CC_BY_NC_ND = (
        "CC-BY-NC-ND",
        _("Creative Commons Attribution-NonCommercial-NoDerivs"),
    )


class CategoryChoice(models.TextChoices):
    RECITATION = "recitation", _("Recitation")
    MUSHAF = "mushaf", _("Mushaf")
    PROGRAM = "program", _("Program")
    LINGUISTIC = "linguistic", _("Linguistic")
    TEXT = "text", _("Text")
    FONT = "font", _("Font")
    SEARCH = "search", _("Search")
    TAJWEED = "tajweed", _("Tajweed")


class StatusChoice(models.TextChoices):
    DRAFT = "draft", _("Draft")
    READY = "ready", _("Ready")


# Categories whose content changes are reviewed: a version is visible to
# consumers only once fully approved and explicitly published.
REVIEWED_CATEGORIES = frozenset({CategoryChoice.TEXT})

# Categories whose consumers are served an explicitly published version
# (``AssetLanguage.published_version``) rather than the newest commit, so a
# publisher can stage a version and roll back. Reviewed categories also need
# every change approved before a version can be published.
PUBLISHED_VERSION_CATEGORIES = REVIEWED_CATEGORIES | {CategoryChoice.MUSHAF, CategoryChoice.FONT}


class AssetTemplateChoice(models.TextChoices):
    """Granularity of a text asset's content rows.

    Chosen when the asset is created and immutable afterwards: it determines
    which unit column every ``AssetVersionEntry`` for the asset is keyed to.
    """

    SURAH = "surah", _("Surah based")
    AYAH = "ayah", _("Ayah based")
    WORD = "word", _("Word based")
    PAGE = "page", _("Page based")
    AYAH_GROUP = "ayah_group", _("Ayah-group based")
    WORD_GROUP = "word_group", _("Word-group based")


# Templates whose rows each cover a publisher-defined range of ayahs / words
# rather than one canonical unit. Only for assets tagged tafsir.
GROUP_TEMPLATES = frozenset({AssetTemplateChoice.AYAH_GROUP, AssetTemplateChoice.WORD_GROUP})


class VersionStateChoice(models.TextChoices):
    """Lifecycle state of an AssetVersion.

    A ``draft`` version holds in-progress per-ayah edits and MUST be excluded
    from every "latest / published versions" query so it never surfaces on the
    public, tenant or developers surfaces. Committing flips it to ``published``,
    at which point newest-wins makes it the latest version (the head). For
    reviewed categories the head is not what consumers see: that is
    ``AssetLanguage.published_version`` (see ``Asset.get_published_version``).
    """

    DRAFT = "draft", _("Draft")
    PUBLISHED = "published", _("Published")


# Extra insert attempts when a new asset's slug is taken by a concurrent create.
SLUG_CONFLICT_RETRIES = 3


# Per-asset distribution channels (all default True). Each flag decides whether the
# asset is visible on one consumer surface; they never affect other surfaces.
ASSET_CHANNEL_FIELDS: tuple[str, ...] = ("in_gallery", "in_public_api", "in_cli", "in_tenants")

# The built-in text asset tags, seeded by migration and protected from deletion.
TAG_TAFSIR = "tafsir"
TAG_TRANSLATION = "translation"


class AssetTag(BaseModel):
    """What kind of text a text asset holds. Itqan staff manage the list; publishers pick from it."""

    slug = models.SlugField(
        max_length=30,
        unique=True,
        validators=[
            RegexValidator(r"^[a-z0-9]+(-[a-z0-9]+)*$", _("Use lowercase letters, digits and single hyphens."))
        ],
        help_text="Stable identifier used in API filters and as the prefix of new package names",
    )
    name = models.CharField(max_length=100, help_text="Display name")
    is_builtin = models.BooleanField(default=False, editable=False, help_text="Built-in tags cannot be deleted")

    class Meta:
        ordering = ["slug"]

    def __str__(self) -> str:
        return self.slug


class Asset(DeleteFilesOnDeleteMixin, BaseModel):
    class MaddLevelChoice(models.TextChoices):

        TWASSUT = "twassut", _("Twassut")
        QASR = "qasr", _("Qasr")

    class MeemBehaviourChoice(models.TextChoices):
        SILAH = "silah", _("Silah")
        SKOUN = "skoun", _("Skoun")

    publisher = models.ForeignKey(
        Publisher,
        on_delete=models.PROTECT,
        related_name="assets",
    )

    status = models.CharField(
        max_length=20,
        choices=StatusChoice,
        default=StatusChoice.DRAFT,
    )

    name = models.CharField(max_length=255, help_text="Asset name")

    slug = models.SlugField(
        allow_unicode=True, unique=True, db_index=True, default="", help_text="URL-friendly slug for the asset"
    )

    description = models.TextField(help_text="Asset description")

    long_description = models.TextField(blank=True, help_text="Extended description")

    thumbnail_url = models.ImageField(
        upload_to=upload_to_asset_thumbnails,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png", "gif", "webp"])],
        help_text="Asset thumbnail image",
    )

    category = models.CharField(
        max_length=20,
        choices=CategoryChoice,
        help_text="Asset category matching resource categories",
    )

    template = models.CharField(
        max_length=10,
        choices=AssetTemplateChoice,
        null=True,
        blank=True,
        help_text=(
            "Content granularity for text assets (translation / tafsir). "
            "Chosen at creation and immutable afterwards. NULL for every other category."
        ),
    )

    mushaf_layout = models.ForeignKey(
        "content.MushafLayout",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assets",
        help_text="Pagination this asset follows. Required when template is 'page', forbidden otherwise.",
    )

    license = models.CharField(max_length=50, choices=LicenseChoice, help_text="Asset license")

    file_size = models.CharField(max_length=50, help_text="Human readable file size e.g. '2.5 MB'")

    format = models.CharField(max_length=50, help_text="File format")

    encoding = models.CharField(max_length=50, default="UTF-8", help_text="Text encoding")

    language = models.CharField(max_length=10, help_text="Asset language code")

    # Recitation-specific fields (maybe needs normalizations later)
    reciter = models.ForeignKey(
        "content.Reciter",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assets",
        help_text="Reciter for recitation assets",
    )
    riwayah = models.ForeignKey(
        "content.Riwayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assets",
        help_text="Riwayah for recitation assets",
    )
    qiraah = models.ForeignKey(
        "content.Qiraah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assets",
        help_text="Qiraah for recitation assets",
    )

    madd_level = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        choices=MaddLevelChoice.choices,
        help_text="Madd level for recitation assets",
    )
    meem_behaviour = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        choices=MeemBehaviourChoice.choices,
        help_text="Meem behaviour for recitation assets",
    )
    year = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Year of recording for recitation assets",
    )
    generate_lower_qualities = models.BooleanField(
        default=False,
        help_text=(
            "Recitation assets: default for new track uploads. When on, the server transcodes each uploaded "
            "track into the lower bitrates in generated_bitrates_kbps, each kept as its own generated quality."
        ),
    )
    generated_bitrates_kbps = models.JSONField(
        default=list,
        blank=True,
        help_text="Recitation assets: default MP3 bitrates (kbps) to generate from uploads, e.g. [128, 64].",
    )

    is_external = models.BooleanField(
        default=False,
        help_text="Whether this asset is external",
    )
    external_url = models.URLField(
        "External URL",
        null=True,
        blank=True,
        help_text="URL for external assets",
    )

    is_open_access = models.BooleanField(
        default=True,
        help_text="Flag to allow consuming the asset directly without the access-request cycle (default enabled).",
    )
    tags = models.ManyToManyField(
        AssetTag,
        blank=True,
        related_name="assets",
        help_text="Text assets only: what kind of text this asset holds",
    )
    in_gallery = models.BooleanField(
        default=True,
        help_text="Distribution channel: shown on the CMS website (assets gallery, detail, download).",
    )
    in_public_api = models.BooleanField(
        default=True,
        help_text="Distribution channel: served by the public developers API (and its recommendations).",
    )
    in_cli = models.BooleanField(
        default=True,
        help_text="Distribution channel: published in the quran-pm CLI package registry.",
    )
    in_tenants = models.BooleanField(
        default=True,
        help_text="Distribution channel: served by the publisher tenant API.",
    )
    shelf = models.ForeignKey(
        "package_manager.Shelf",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="assets",
        help_text="Community shelf the asset is published on; empty for official packages",
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    category="recitation",
                    reciter__isnull=False,
                    qiraah__isnull=False,
                )
                | models.Q(
                    ~models.Q(category="recitation"),
                    reciter__isnull=True,
                ),
                name="asset_recitation_fields_consistency",
            ),
            models.CheckConstraint(
                condition=models.Q(is_external=False, external_url__isnull=True)
                | models.Q(is_external=True, external_url__isnull=False),
                name="asset_external_url_consistency",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    category=CategoryChoice.TEXT,
                    template__isnull=False,
                )
                | models.Q(
                    ~models.Q(category=CategoryChoice.TEXT),
                    template__isnull=True,
                ),
                name="asset_template_required_for_text",
            ),
            models.CheckConstraint(
                # Three branches, not two. With only two, a row with template
                # IS NULL and a layout set evaluates to SQL NULL (branch A is
                # NULL AND TRUE; branch B is TRUE AND FALSE), and Postgres
                # treats a NULL CHECK result as satisfied -- so a font asset
                # could carry a mushaf layout. The third branch closes that.
                #
                # Branch A also needs its own explicit `template__isnull=False`:
                # `template=PAGE` alone is a plain SQL equality, which is NULL
                # (not FALSE) when template IS NULL. Without the explicit
                # not-null check, `mushaf_layout__isnull=False AND template=PAGE`
                # degrades to `TRUE AND NULL = NULL` for a non-page asset that
                # carries a layout, and NULL OR ... OR ... is satisfied by
                # Postgres exactly like the original two-branch hole -- the
                # not-null check turns that into a definite FALSE instead.
                condition=models.Q(
                    template=AssetTemplateChoice.PAGE,
                    template__isnull=False,
                    mushaf_layout__isnull=False,
                )
                | models.Q(
                    ~models.Q(template=AssetTemplateChoice.PAGE),
                    template__isnull=False,
                    mushaf_layout__isnull=True,
                )
                | models.Q(template__isnull=True, mushaf_layout__isnull=True),
                name="asset_mushaf_layout_consistency",
            ),
        ]

    def __str__(self) -> str:
        return f"Asset(name={self.name}, category={self.category})"

    @classmethod
    def from_db(cls, db: str | None, field_names: Sequence[str], values: Sequence[Any]) -> "Asset":
        instance = super().from_db(db, field_names, values)
        instance._snapshot_template_fields(field_names, values)
        return instance

    def refresh_from_db(self, *args, **kwargs) -> None:
        """Re-take the template snapshot after a refresh.

        ``Model.refresh_from_db`` assigns values with ``setattr`` and never
        routes through ``from_db``, so without this the guard would compare a
        freshly-loaded template against a stale snapshot and reject an
        unrelated save.
        """
        super().refresh_from_db(*args, **kwargs)
        self._snapshot_template_fields()

    def _snapshot_template_fields(
        self,
        field_names: Sequence[str] | None = None,
        values: Sequence[Any] | None = None,
    ) -> None:
        """Record the persisted template so ``save`` can detect a mutation.

        Read from the raw row rather than off the instance: on a deferred load
        (``.only()`` / ``.defer()``) the attributes are unset, and touching one
        triggers a refresh that re-enters ``from_db`` and recurses until
        RecursionError. When the row did not carry both fields the snapshot is
        marked unknown and ``save`` skips the comparison rather than guessing.
        """
        if field_names is None:
            loaded = {"template": self.template, "mushaf_layout_id": self.mushaf_layout_id}
        else:
            loaded = dict(zip(field_names, values, strict=False))
        self._template_snapshot_loaded = "template" in loaded and "mushaf_layout_id" in loaded
        self._loaded_template = loaded.get("template")
        self._loaded_mushaf_layout_id = loaded.get("mushaf_layout_id")

    def save(self, *args, **kwargs) -> None:
        if (
            self.pk is not None
            and getattr(self, "_template_snapshot_loaded", False)
            and (self.template != self._loaded_template or self.mushaf_layout_id != self._loaded_mushaf_layout_id)
        ):
            raise ItqanError(
                error_name="asset_template_immutable",
                message=_("An asset's template cannot be changed after creation."),
                status_code=400,
            )
        if self.riwayah_id and not self.qiraah_id:
            self.qiraah_id = self.riwayah.qiraah_id
        if not self.slug:
            base_slug = slugify_name(self.name_en, self.name_ar) or f"asset-{self.pk or 0}"
            slug = base_slug
            counter = 1
            while self.__class__.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base_slug[:40]}-{counter}"
                counter += 1
            self.slug = slug
        if not self._state.adding:
            super().save(*args, **kwargs)
            return
        # The slug's uniqueness is checked before the insert, so a concurrent create can take it
        # in between: retry new assets with a numeric suffix instead of failing with a 500.
        base_slug = self.slug
        for attempt in range(2, 2 + SLUG_CONFLICT_RETRIES):
            try:
                with transaction.atomic():
                    super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                if "content_asset_slug" not in str(exc):
                    raise
                logger.warning("asset: slug taken on insert, retrying [slug=%s]", self.slug)
                self.slug = f"{base_slug[:44]}-{attempt}"
        super().save(*args, **kwargs)

    @staticmethod
    def _parse_file_size_to_bytes(file_size_str):
        """Convert human readable file size to bytes"""
        if not file_size_str:
            return 0

        # Extract number and unit from string like "2.5 MB"
        match = re.match(r"([0-9.]+)\s*([KMGTPE]?B)", file_size_str.upper())
        if not match:
            return 0

        size, unit = match.groups()
        size = float(size)

        units = {
            "B": 1,
            "KB": 1024,
            "MB": 1024**2,
            "GB": 1024**3,
            "TB": 1024**4,
            "PB": 1024**5,
            "EB": 1024**6,
        }

        return int(size * units.get(unit, 1))

    def get_latest_version(self, language: str | None = None):
        """Latest published version, optionally scoped to a language.

        ``language=None`` falls back to the asset's source language, preserving
        the original single-language behaviour for existing callers.
        """
        lang = language or self.language
        return (
            self.versions.filter(state=VersionStateChoice.PUBLISHED, asset_language__language=lang)
            .order_by("-created_at", "-id")
            .first()
        )

    def get_published_version(self, language: str | None = None) -> "AssetVersion | None":
        """The version consumers are served for a language.

        Translations, tafsirs, mushafs and fonts serve whichever version was
        explicitly published (``AssetLanguage.published_version``) — committing a
        version does not make it visible. Every other category keeps newest-wins,
        skipping versions an admin removed (a published version can't be removed).
        """
        if self.category not in PUBLISHED_VERSION_CATEGORIES:
            # A recitation's numbered versions (snapshots of a quality) are not files to
            # download: consumers get the live JSON export row, as before versions existed.
            return (
                self.versions.filter(
                    served_newest_wins_version_q(self.category),
                    asset_language__language=language or self.language,
                )
                .order_by("-created_at")
                .first()
            )
        lang = language or self.language
        rendition = self.languages.filter(language=lang).select_related("published_version").first()
        return rendition.published_version if rendition is not None else None

    def get_or_create_source_language(self) -> "AssetLanguage":
        """Return the asset's source-language rendition, creating it if missing.

        The source language matches ``self.language``. Any version created without
        an explicit language belongs here (single-language flows), so this is the
        default used by ``AssetVersion.save()``.
        """
        source, created = AssetLanguage.objects.get_or_create(
            asset=self,
            language=self.language,
            defaults={"is_source": True, "status": StatusChoice.READY},
        )
        # The source rendition starts available (READY); after that its availability
        # is the publisher's to toggle, like any other language. Repair a source row
        # that was created as a plain translation.
        if not source.is_source:
            source.is_source = True
            source.save(update_fields=["is_source"])
        return source

    def text_columns(self) -> list["AssetColumn"]:
        """The asset's text columns in order (translations / tafsirs only). Read-only.

        Every text asset has at least one column: one with no rows yet (a freshly
        created asset) reads as the default ``text`` column, unsaved. Writes that
        need saved columns use ``ensure_text_columns``.
        """
        if self.category not in REVIEWED_CATEGORIES:
            return []
        return list(self.columns.all()) or [AssetColumn(asset=self, key=DEFAULT_COLUMN_KEY, order=0)]

    def ensure_text_columns(self) -> list["AssetColumn"]:
        """``text_columns``, first saving the default column when the asset has none
        (created lazily, like the source rendition). For write paths only."""
        if self.category not in REVIEWED_CATEGORIES:
            return []
        columns = list(self.columns.all())
        if columns:
            return columns
        default, _created = AssetColumn.objects.get_or_create(asset=self, key=DEFAULT_COLUMN_KEY, defaults={"order": 0})
        return [default]

    @property
    def human_readable_size(self):
        """Get file size in bytes (computed from human readable)"""
        return self._parse_file_size_to_bytes(self.file_size)


DEFAULT_COLUMN_KEY = "text"


class AssetColumn(BaseModel):
    """One named text column of a translation / tafsir.

    Every unit row of the asset holds one cell per column (``AssetVersionEntry``).
    The ``key`` is what files and APIs use — the CSV header — and is the same in
    every language; ``label`` (translated en/ar) is only for display. Once a
    committed version contains a column, its key can no longer change and the
    column can no longer be deleted. History is registered in translation.py,
    after modeltranslation adds label_en/label_ar.
    """

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="columns")
    key = models.CharField(max_length=64, help_text="CSV header / API name, e.g. 'question'")
    label = models.CharField(max_length=255, blank=True, default="", help_text="Display name; translated to en/ar.")
    order = models.PositiveIntegerField(default=0, help_text="Position in files and in the editor")

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(fields=["asset", "key"], name="unique_column_key_per_asset"),
        ]

    def __str__(self) -> str:
        return f"AssetColumn(asset_id={self.asset_id}, key={self.key})"


class AssetLanguage(BaseModel):
    """One language an asset provides content in (source + translations).

    A text asset (translation / tafsir) has one source-language rendition plus
    any number of translated renditions, each with its own version history.
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="languages")

    language = models.CharField(max_length=10, help_text="Language code, e.g. 'ar', 'es'")
    is_source = models.BooleanField(
        default=False,
        help_text="True for the asset's original/source language (at most one per asset).",
    )
    status = models.CharField(
        max_length=20,
        choices=StatusChoice,
        default=StatusChoice.DRAFT,
        help_text=(
            "Consumer availability of this language rendition. DRAFT hides it from "
            "consumers (a translation in progress, or a source the publisher hid); "
            "READY makes it downloadable. The source language is created READY. The "
            "asset's own Asset.status remains the overarching gate."
        ),
    )
    published_version = models.ForeignKey(
        "content.AssetVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=(
            "The version consumers are served for this language (translations / tafsirs). "
            "Set only by publishing a fully approved version; empty means nothing is visible."
        ),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["asset", "language"], name="unique_language_per_asset"),
            models.UniqueConstraint(
                fields=["asset"],
                condition=models.Q(is_source=True),
                name="unique_source_language_per_asset",
            ),
        ]

    def __str__(self):
        return f"AssetLanguage(asset_id={self.asset_id}, language={self.language}, source={self.is_source})"


def served_newest_wins_version_q(category: str) -> models.Q:
    """The versions a newest-wins category (not in ``PUBLISHED_VERSION_CATEGORIES``) may serve;
    the newest per language is served (``Asset.get_published_version``). Committed and not
    removed by an admin. For a recitation, only its JSON export rows (a quality's numbered
    versions are pins, B40) that still hold a file: the export of a quality apps don't get
    (hidden or unpublished) is withdrawn, its file removed."""
    q = models.Q(state=VersionStateChoice.PUBLISHED, removed_at__isnull=True, recitation_quality__isnull=True)
    if category == CategoryChoice.RECITATION:
        q &= models.Q(file_url__isnull=False) & ~models.Q(file_url="")
    return q


def consumer_visible_q() -> models.Q:
    """Assets that may be listed to consumers (gallery, recommendations).

    A published-version category (translation / tafsir / mushaf / font) is listed
    only while at least one of its languages is available (READY) and has a
    published version — hiding every language takes the asset out of the gallery.
    Other categories are unaffected.
    """
    visible_language = AssetLanguage.objects.filter(
        asset=models.OuterRef("pk"),
        status=StatusChoice.READY,
        published_version__isnull=False,
    )
    return (
        ~models.Q(category__in=PUBLISHED_VERSION_CATEGORIES) | models.Q(models.Exists(visible_language))
    ) & served_recitation_q()


def served_recitation_q() -> models.Q:
    """Recitations are listed to consumers only once a visible quality has a published
    version: until its first publish a recitation serves nothing (B40). Other categories
    are unaffected."""
    served_quality = RecitationQuality.objects.filter(
        asset=models.OuterRef("pk"),
        is_visible=True,
        published_version__isnull=False,
    )
    return ~models.Q(category=CategoryChoice.RECITATION) | models.Q(models.Exists(served_quality))


class AssetVersion(DeleteFilesOnDeleteMixin, BaseModel):
    # History is registered in translation.py, after modeltranslation adds
    # label_en/label_ar/summary_en/summary_ar, so the audit table records them.

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="versions")

    asset_language = models.ForeignKey(
        "content.AssetLanguage",
        on_delete=models.PROTECT,
        related_name="versions",
        # Nullable at the DB level so tooling (model_bakery) doesn't fabricate a
        # bogus rendition; save() always assigns the source language when unset,
        # and AssetVersion is never bulk-created, so it is effectively required.
        null=True,
        blank=True,
        help_text="Language rendition this version belongs to (defaults to the source language).",
    )

    name = models.CharField(
        max_length=255,
        help_text=(
            "Asset version name. For tafsirs and translations this is the version number "
            "('major.minor'), issued by the server and immutable; blank on drafts."
        ),
    )

    label = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Human-readable version name (tafsirs and translations); translated to en/ar.",
    )

    summary = models.TextField(blank=True, help_text="Asset version summary; translated to en/ar.")

    file_url = models.FileField(
        upload_to=upload_to_asset_files,
        blank=True,
        null=True,
        validators=[
            FileExtensionValidator(
                allowed_extensions=[
                    "pdf",
                    "doc",
                    "docx",
                    "txt",
                    "zip",
                    "tar",
                    "gz",
                    "json",
                    "xml",
                    "csv",
                ],
            ),
        ],
        help_text="Direct file for asset",
    )

    size_bytes = models.PositiveBigIntegerField(default=0, help_text="File size in bytes")

    state = models.CharField(
        max_length=20,
        choices=VersionStateChoice,
        default=VersionStateChoice.PUBLISHED,
        db_index=True,
        help_text="Lifecycle state. Draft versions are excluded from 'latest' and public listings.",
    )

    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_asset_versions",
        help_text="User who created this version (e.g. started the draft).",
    )

    content_edited = models.BooleanField(
        default=False,
        help_text=(
            "True once a draft's per-ayah entries have been edited after seeding. "
            "Publishing an unedited draft would just duplicate the latest version, "
            "so it is disallowed."
        ),
    )

    # Package manager (quran-pm CLI) availability; see PackageRegistryService.version_statuses.
    first_published_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When this version was first made the published version. "
            "It stays set after a rollback, so lockfiles pinned to it keep installing (withdrawn)."
        ),
    )
    withdrawal_reason = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text=(
            "Why the publisher rolled back past this version (set when an older version is "
            "published, cleared when this one is published again); shown by the quran-pm CLI."
        ),
    )
    removed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Removed by an Itqan admin: never installed or served to consumers again.",
    )
    removed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="removed_asset_versions"
    )
    removal_reason = models.CharField(max_length=500, blank=True, default="")
    column_keys = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Translations / tafsirs: the ordered text column keys this version was committed with — "
            "its file's layout. Empty on drafts, which follow the asset's current columns."
        ),
    )

    recitation_quality = models.ForeignKey(
        "content.RecitationQuality",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="versions",
        help_text=(
            "Recitations: the quality this numbered version is a snapshot of (its tracks are "
            "RecitationVersionTrack rows). Empty on every other version, including a recitation's "
            "live JSON export row, which is named after the quality slug."
        ),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["recitation_quality", "name"],
                condition=models.Q(recitation_quality__isnull=False),
                name="unique_recitation_version_name_per_quality",
            ),
            # At most one in-flight draft per (asset, language) (shared, get-or-create).
            models.UniqueConstraint(
                fields=["asset", "asset_language"],
                condition=models.Q(state=VersionStateChoice.DRAFT),
                name="unique_draft_version_per_asset_language",
            ),
        ]

    def save(self, *args, **kwargs):
        # A version with no explicit language belongs to the asset's source
        # language (single-language flows: uploads, recitation, mushaf, fonts).
        if self.asset_language_id is None and self.asset_id:
            self.asset_language = self.asset.get_or_create_source_language()
        # Invariant: a version's asset must match its language rendition's asset.
        if self.asset_language_id and self.asset_id != self.asset_language.asset_id:
            self.asset_id = self.asset_language.asset_id
        # A committed text version keeps the columns it was committed with — its file
        # layout — whichever path committed it (editor, upload, restore, add-language).
        if self.state == VersionStateChoice.PUBLISHED and not self.column_keys and self.asset_id:
            keys = [column.key for column in self.asset.text_columns()]
            if keys:
                self.column_keys = keys
                if kwargs.get("update_fields") is not None:
                    kwargs["update_fields"] = [*kwargs["update_fields"], "column_keys"]
        super().save(*args, **kwargs)

    def __str__(self):
        return f"AssetVersion(asset={self.asset.name}, name={self.name})"

    @property
    def resolved_column_keys(self) -> list[str]:
        """The text column keys of this version: frozen at commit, else the asset's current ones."""
        if self.column_keys:
            return list(self.column_keys)
        return [column.key for column in self.asset.text_columns()]

    def publishing_rolls_back(self, published: "AssetVersion | None" = None) -> bool:
        """Whether publishing this version goes back to before ``published`` (by
        default its language's published version): a rollback, which needs a
        reason that the quran-pm CLI shows to projects locked to a newer version."""
        if published is None and self.asset_language_id:
            published = self.asset_language.published_version
        return published is not None and (self.created_at, self.pk) < (published.created_at, published.pk)

    @property
    def resolved_language(self) -> str:
        """The language code this version belongs to.

        Its ``asset_language`` when set, else the asset's source language — legacy
        rows predate per-language renditions and belong to the source. Authorization
        gates the version by this value, so the fallback must live in exactly one
        place rather than being re-derived per call site.
        """
        if self.asset_language_id:
            return self.asset_language.language
        return self.asset.language

    @property
    def human_readable_size(self):
        """Convert bytes to human readable format"""
        if self.size_bytes == 0:
            return "0 B"

        import math

        size = self.size_bytes
        units = ["B", "KB", "MB", "GB", "TB", "PB", "EB"]

        if size == 0:
            return "0 B"

        i = math.floor(math.log(size, 1024))
        p = math.pow(1024, i)
        s = round(size / p, 2)

        return f"{s} {units[i]}"


def _only_units_set(*names: str) -> models.Q:
    """Exactly the given unit columns are set; every other unit column is null."""
    columns = ("surah", "ayah", "word", "page_no", "from_ayah", "to_ayah", "from_word", "to_word")
    return models.Q(**{f"{column}__isnull": column not in names for column in columns})


# A row is keyed to exactly one unit: a single surah / ayah / word / page, or a
# whole ayah range or word range (both ends set).
_EXACTLY_ONE_UNIT = (
    _only_units_set("surah")
    | _only_units_set("ayah")
    | _only_units_set("word")
    | _only_units_set("page_no")
    | _only_units_set("from_ayah", "to_ayah")
    | _only_units_set("from_word", "to_word")
)


class AssetVersionEntry(BaseModel):
    """Per-unit content of a text-based asset version (translation / tafsir).

    The unit is whichever one the asset's template names — a surah, an ayah, a
    word, a mushaf page, or a range of ayahs / words (group templates) — and
    exactly one unit (a range counts as one: both its ends) is set per row
    (enforced by ``entry_exactly_one_unit``).

    Editing happens row-by-row against these entries rather than the version's
    uploaded file, so a single edit never rewrites a file. Coverage is sparse:
    a version may have entries for only a subset of ayahs.
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    version = models.ForeignKey(
        AssetVersion,
        on_delete=models.CASCADE,
        related_name="entries",
        help_text="Asset version this entry belongs to",
    )
    surah = models.ForeignKey(
        "quran.Surah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Canonical surah (1-114) — set only for surah-template assets",
    )
    ayah = models.ForeignKey(
        "quran.Ayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Canonical ayah (1-6236) — set only for ayah-template assets",
    )
    word = models.ForeignKey(
        "quran.Word",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Canonical word — set only for word-template assets",
    )
    page_no = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Page within the asset's MushafLayout — set only for page-template assets",
    )
    from_ayah = models.ForeignKey(
        "quran.Ayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range start — set only for ayah-group-template assets",
    )
    to_ayah = models.ForeignKey(
        "quran.Ayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range end — set only for ayah-group-template assets",
    )
    from_word = models.ForeignKey(
        "quran.Word",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range start — set only for word-group-template assets",
    )
    to_word = models.ForeignKey(
        "quran.Word",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range end — set only for word-group-template assets",
    )
    column = models.ForeignKey(
        "content.AssetColumn",
        on_delete=models.CASCADE,
        related_name="entries",
        # No real default: ``save()`` fills the asset's first column. Declaring one
        # keeps factories (model_bakery) from inventing an unrelated column.
        default=None,
        help_text="The text column this cell belongs to",
    )
    text = models.TextField(blank=True, help_text="Translation / tafsir text for this ayah")
    order = models.PositiveIntegerField(default=0, help_text="Display order (defaults to the canonical ayah index)")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=_EXACTLY_ONE_UNIT,
                name="entry_exactly_one_unit",
            ),
            models.UniqueConstraint(fields=["version", "ayah", "column"], name="unique_entry_per_version_ayah_column"),
            models.UniqueConstraint(
                fields=["version", "surah", "column"], name="unique_entry_per_version_surah_column"
            ),
            models.UniqueConstraint(fields=["version", "word", "column"], name="unique_entry_per_version_word_column"),
            models.UniqueConstraint(
                fields=["version", "page_no", "column"], name="unique_entry_per_version_page_column"
            ),
            models.UniqueConstraint(
                fields=["version", "from_ayah", "to_ayah", "column"],
                condition=models.Q(from_ayah__isnull=False),
                name="unique_entry_per_version_ayah_range_column",
            ),
            models.UniqueConstraint(
                fields=["version", "from_word", "to_word", "column"],
                condition=models.Q(from_word__isnull=False),
                name="unique_entry_per_version_word_range_column",
            ),
            models.CheckConstraint(
                condition=models.Q(from_ayah__isnull=True) | models.Q(from_ayah__lte=models.F("to_ayah")),
                name="entry_ayah_range_ordered",
            ),
            models.CheckConstraint(
                condition=models.Q(from_word__isnull=True) | models.Q(from_word__lte=models.F("to_word")),
                name="entry_word_range_ordered",
            ),
        ]
        indexes = [
            models.Index(fields=["version", "order"]),
        ]

    def __str__(self) -> str:
        return f"AssetVersionEntry(version={self.version_id}, unit={self.unit_id})"

    def save(self, *args, **kwargs):
        # A cell saved without a column belongs to the asset's first column. Only
        # single-row saves (tests, the shell) rely on this: the repositories write
        # cells with bulk_create, which skips save(), and always set the column.
        if self.column_id is None and self.version_id is not None:
            self.column = self.version.asset.ensure_text_columns()[0]
        super().save(*args, **kwargs)

    @property
    def unit_id(self) -> int | None:
        """The canonical id of whichever unit this entry is keyed to.

        None only on an unsaved instance with no unit set — the
        ``entry_exactly_one_unit`` constraint guarantees exactly one on any
        persisted row. Tested explicitly rather than by truthiness, so a
        legitimate zero would not fall through to the next unit.
        """
        return unit_key_of([getattr(self, name) for name in UNIT_VALUE_FIELDS])


class ChangeTypeChoice(models.TextChoices):
    ADDED = "added", _("Added")
    MODIFIED = "modified", _("Modified")
    REMOVED = "removed", _("Removed")


class AssetVersionChange(BaseModel):
    """One changed unit in a commit — the stored per-unit diff vs the predecessor.

    Each published commit (AssetVersion) records its delta here, so the history
    view can show what changed without recomputing, and pruned commits (whose full
    entries were dropped) can be reconstructed by replaying these deltas.
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    version = models.ForeignKey(AssetVersion, on_delete=models.CASCADE, related_name="changes")

    surah = models.ForeignKey(
        "quran.Surah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Canonical surah (1-114) — set only for surah-template assets",
    )
    ayah = models.ForeignKey(
        "quran.Ayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Canonical ayah (1-6236) — set only for ayah-template assets",
    )
    word = models.ForeignKey(
        "quran.Word",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Canonical word — set only for word-template assets",
    )
    page_no = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Page within the asset's MushafLayout — set only for page-template assets",
    )
    from_ayah = models.ForeignKey(
        "quran.Ayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range start — set only for ayah-group-template assets",
    )
    to_ayah = models.ForeignKey(
        "quran.Ayah",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range end — set only for ayah-group-template assets",
    )
    from_word = models.ForeignKey(
        "quran.Word",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range start — set only for word-group-template assets",
    )
    to_word = models.ForeignKey(
        "quran.Word",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        # No index of its own: the range unique constraint covers lookups, and
        # every non-group row would otherwise add an index entry.
        db_index=False,
        help_text="Range end — set only for word-group-template assets",
    )
    column = models.ForeignKey(
        "content.AssetColumn",
        # RESTRICT, not PROTECT: deleting the whole asset still cascades through its
        # versions, while deleting the column alone is refused.
        on_delete=models.RESTRICT,
        related_name="changes",
        # No real default: ``save()`` fills the asset's first column. Declaring one
        # keeps factories (model_bakery) from inventing an unrelated column.
        default=None,
        # Empty only on a recitation version's surah changes (B40), which have no text column.
        null=True,
        blank=True,
        help_text="The text column of the changed cell; empty on a recitation version's surah change",
    )
    change_type = models.CharField(max_length=10, choices=ChangeTypeChoice)
    old_text = models.TextField(blank=True, help_text="Previous text; empty for added")
    new_text = models.TextField(blank=True, help_text="New text; empty for removed")
    order = models.PositiveIntegerField(default=0, help_text="Ayah index, for display ordering")

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=_EXACTLY_ONE_UNIT,
                name="change_exactly_one_unit",
            ),
            models.UniqueConstraint(fields=["version", "ayah", "column"], name="unique_change_per_version_ayah_column"),
            models.UniqueConstraint(
                fields=["version", "surah", "column"], name="unique_change_per_version_surah_column"
            ),
            models.UniqueConstraint(fields=["version", "word", "column"], name="unique_change_per_version_word_column"),
            models.UniqueConstraint(
                fields=["version", "page_no", "column"], name="unique_change_per_version_page_column"
            ),
            models.UniqueConstraint(
                fields=["version", "from_ayah", "to_ayah", "column"],
                condition=models.Q(from_ayah__isnull=False),
                name="unique_change_per_version_ayah_range_column",
            ),
            models.UniqueConstraint(
                fields=["version", "from_word", "to_word", "column"],
                condition=models.Q(from_word__isnull=False),
                name="unique_change_per_version_word_range_column",
            ),
            models.CheckConstraint(
                condition=models.Q(from_ayah__isnull=True) | models.Q(from_ayah__lte=models.F("to_ayah")),
                name="change_ayah_range_ordered",
            ),
            models.CheckConstraint(
                condition=models.Q(from_word__isnull=True) | models.Q(from_word__lte=models.F("to_word")),
                name="change_word_range_ordered",
            ),
        ]
        indexes = [
            models.Index(fields=["version", "order"]),
        ]

    def __str__(self) -> str:
        return f"AssetVersionChange(version_id={self.version_id}, unit={self.unit_id}, {self.change_type})"

    def save(self, *args, **kwargs):
        # As on AssetVersionEntry: a fallback for single-row saves only. A recitation
        # version's surah change (B40) has no text column.
        if self.column_id is None and self.version_id is not None and self.version.recitation_quality_id is None:
            self.column = self.version.asset.ensure_text_columns()[0]
        super().save(*args, **kwargs)

    @property
    def unit_id(self) -> int | None:
        """The canonical id of whichever unit this change is keyed to.

        None only on an unsaved instance with no unit set — the
        ``change_exactly_one_unit`` constraint guarantees exactly one on any
        persisted row. Tested explicitly rather than by truthiness, so a
        legitimate zero would not fall through to the next unit.
        """
        return unit_key_of([getattr(self, name) for name in UNIT_VALUE_FIELDS])


class ReviewStateChoice(models.TextChoices):
    APPROVED = "approved", _("Approved")
    COMMENTED = "commented", _("Commented")


class AssetVersionChangeReview(BaseModel):
    """A reviewer's outcome for a single AssetVersionChange (audit-only).

    Absence of a row means the change is unreviewed. ``reviewed_by`` /
    ``reviewed_at`` record who set the current state, for auditing.
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    change = models.OneToOneField(AssetVersionChange, on_delete=models.CASCADE, related_name="review")
    state = models.CharField(max_length=20, choices=ReviewStateChoice)
    comment = models.TextField(blank=True, help_text="Reviewer comment; required when state is commented")
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name="+")
    reviewed_at = models.DateTimeField()

    def __str__(self):
        return f"AssetVersionChangeReview(change_id={self.change_id}, state={self.state})"


class AssetPreview(DeleteFilesOnDeleteMixin, BaseModel):
    """
    Visual images for an Asset
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    asset = models.ForeignKey("content.Asset", on_delete=models.CASCADE, related_name="previews")

    image_url = models.ImageField(
        upload_to=upload_to_asset_preview_images,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png", "gif", "webp"])],
        help_text="Preview image",
    )
    title = models.CharField(max_length=255, blank=True, default="")
    description = models.TextField(blank=True, default="")
    order = models.PositiveIntegerField(default=1, help_text="Display order")

    def __str__(self):
        return f"AssetPreview(asset={self.asset.name}, order={self.order})"


class AssetAccessRequest(BaseModel):
    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    class StatusChoice(models.TextChoices):

        PENDING = "pending", _("Pending")
        APPROVED = "approved", _("Approved")
        REJECTED = "rejected", _("Rejected")

    class IntendedUseChoice(models.TextChoices):
        COMMERCIAL = "commercial", _("Commercial")
        NON_COMMERCIAL = "non-commercial", _("Non-Commercial")

    developer_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="asset_requests", db_index=True)

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="access_requests", db_index=True)

    status = models.CharField(
        max_length=20,
        choices=StatusChoice,
        default=StatusChoice.PENDING,
    )

    developer_access_reason = models.TextField(help_text="Reason for requesting access - used in V1 UI")

    intended_use = models.CharField(
        max_length=20,
        choices=IntendedUseChoice.choices,
        help_text="Commercial or non-commercial use",
    )

    approved_at = models.DateTimeField(null=True, blank=True, help_text="When request was approved")

    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_asset_requests",
    )

    rejected_at = models.DateTimeField(null=True, blank=True, help_text="When request was rejected")

    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="rejected_asset_requests",
    )

    rejection_reason = models.TextField(
        blank=True, help_text="Reason shown to the developer when a request is rejected"
    )

    class Meta:
        indexes = [
            models.Index(fields=["developer_user", "asset"]),
        ]

    def __str__(self):
        return f"AssetAccessRequest(user={self.developer_user.email}, asset={self.asset.name}, status={self.status})"


class AssetAccess(BaseModel):
    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    asset_access_request = models.OneToOneField(
        AssetAccessRequest, on_delete=models.CASCADE, related_name="access_grant"
    )

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="asset_accesses", db_index=True)

    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name="user_accesses", db_index=True)
    effective_license = models.CharField(
        max_length=50,
        choices=LicenseChoice,
        help_text="Access license at time of grant",
    )

    granted_at = models.DateTimeField(auto_now_add=True, help_text="When access was granted")

    expires_at = models.DateTimeField(null=True, blank=True, help_text="When access expires (null = never expires)")

    download_url = models.URLField(
        blank=True,
        help_text="Direct download URL, can contain signed URL if needed",
    )

    class Meta:
        unique_together = ["user", "asset"]

    def __str__(self):
        return f"AssetAccess(user_id={self.user_id}, asset_id={self.asset_id})"

    @property
    def is_active(self):
        """Check if access is currently active (not expired)"""
        if not self.expires_at:
            return True  # Never expires

        return timezone.now() < self.expires_at

    @property
    def is_expired(self):
        """Check if access has expired"""
        return not self.is_active

    def get_download_url(self):
        """Get the download URL for this access"""
        if self.download_url:
            return self.download_url
        published = self.asset.get_published_version()
        return published.file_url.url if published and published.file_url else None


class UsageEvent(BaseModel):
    class UsageKindChoice(models.TextChoices):
        FILE_DOWNLOAD = "file_download", _("File Download")
        VIEW = "view", _("View")
        API_ACCESS = "api_access", _("API Access")

    developer_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="usage_events", db_index=True)

    usage_kind = models.CharField(max_length=20, choices=UsageKindChoice.choices, help_text="Type of usage event")

    asset_id = models.PositiveIntegerField(help_text="Asset ID the event refers to")

    metadata = models.JSONField(default=dict, help_text="Additional event metadata")

    ip_address = models.GenericIPAddressField(null=True, blank=True, help_text="User IP address")

    user_agent = models.TextField(blank=True, help_text="User browser/client information")
    effective_license = models.CharField(max_length=50, choices=LicenseChoice, help_text="License at time of usage")

    class Meta:
        indexes = [
            models.Index(fields=["developer_user", "usage_kind"]),
            models.Index(fields=["created_at", "usage_kind"]),
        ]

    def __str__(self):
        return f"UsageEvent(user={self.developer_user_id}, kind={self.usage_kind}, asset={self.asset_id})"

    @classmethod
    def get_user_stats(cls, user):
        """Get usage statistics for a user"""
        events = cls.objects.filter(developer_user=user)

        return {
            "total_events": events.count(),
            "downloads": events.filter(usage_kind="file_download").count(),
            "views": events.filter(usage_kind="view").count(),
            "api_calls": events.filter(usage_kind="api_access").count(),
            "asset_interactions": events.count(),
        }

    @classmethod
    def get_asset_stats(cls, asset):
        """Get usage statistics for an asset"""
        events = cls.objects.filter(asset_id=asset.id)

        return {
            "total_events": events.count(),
            "downloads": events.filter(usage_kind="file_download").count(),
            "views": events.filter(usage_kind="view").count(),
            "api_calls": events.filter(usage_kind="api_access").count(),
            "unique_users": events.values("developer_user").distinct().count(),
        }


class Reciter(BaseModel):
    """Quran reciter/qari (e.g. Mshari Al-Afasi, Saad Al-Ghamidi, etc)"""

    name = models.CharField(max_length=255, unique=True)

    slug = models.SlugField(unique=True, allow_unicode=True, db_index=True)
    image_url = models.ImageField(
        upload_to=upload_to_reciter_image,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png", "gif", "webp"])],
        help_text="Icon/logo image - used in V1 UI: Publisher Page",
    )
    bio = models.TextField(blank=True)
    date_of_death = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    nationality = CountryField(blank=True, default="")

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = slugify_name(self.name_en, self.name_ar)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Reciter(name={self.name})"


class Qiraah(BaseModel):
    """Quran recitation method/school (e.g. Qiraah Asim, Qiraah Nafi, etc)"""

    name = models.CharField(max_length=255, unique=True)
    slug = models.SlugField(unique=True, allow_unicode=True, db_index=True)
    bio = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = slugify_name(self.name_en, self.name_ar)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Qiraah(name={self.name})"


class Riwayah(BaseModel):
    """Quran recitation tradition/transmission (e.g. Hafs, Warsh, etc)"""

    qiraah = models.ForeignKey(
        Qiraah,
        on_delete=models.PROTECT,
        related_name="riwayahs",
        help_text="Parent Qiraah (recitation method)",
    )
    name = models.CharField(max_length=255)
    slug = models.SlugField(allow_unicode=True, db_index=True)
    bio = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = [["qiraah", "name"]]
        indexes = [
            models.Index(fields=["qiraah", "slug"]),
        ]

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            self.slug = slugify_name(self.name_en, self.name_ar)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Riwayah(name={self.name})"


class MushafLayout(BaseModel):
    """A printed mushaf's pagination, referenced by page-based text assets.

    Pages are opaque numbered slots (1..``page_count``). There is deliberately
    no page-to-ayah mapping: an ayah can straddle a page boundary, so a
    page-to-ayah-range map would be lossy.
    """

    name = models.CharField(max_length=128, unique=True, help_text="Layout name, e.g. 'Madani 604'")
    page_count = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(1)],
        help_text="Number of pages in this mushaf printing",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return f"MushafLayout(name={self.name}, pages={self.page_count})"


class RecitationQuality(BaseModel):
    """
    A variant of a recitation Asset holding its own full set of surah tracks.

    The same recitation by the same reciter may be published in several forms
    (clear sound, with echo and delay, 128kbps, 320kbps, video). Each form is a
    quality under the one Asset, so the recitation keeps a single page instead of
    being split across separate Assets.

    Every Asset has exactly one quality flagged ``is_default``, which is what the
    APIs serve when the caller does not name a quality.
    """

    DEFAULT_NAME_AR = "افتراضي"

    DEFAULT_NAME_EN = "Default"
    DEFAULT_SLUG = "default"

    asset = models.ForeignKey(
        Asset,
        on_delete=models.CASCADE,
        related_name="recitation_qualities",
        help_text="Parent Asset representing the recitation set",
    )
    name = models.CharField(max_length=255, help_text="Quality/variant name e.g. 'Clear', 'With echo', '128kbps'")
    slug = models.SlugField(
        allow_unicode=True,
        db_index=True,
        default="",
        help_text="URL-friendly slug, unique per asset. Used as the ?quality= API query value.",
    )
    is_default = models.BooleanField(
        default=False,
        help_text="The quality served when the API caller does not specify one. Exactly one per asset.",
    )
    is_visible = models.BooleanField(
        default=True,
        db_index=True,
        help_text="When false, the quality is omitted from public/tenant APIs and its timings export is withdrawn.",
    )
    published_version = models.ForeignKey(
        "AssetVersion",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text=(
            "The recitation version apps get (B40). Its tracks are the quality's is_published rows; "
            "empty until a first version is published, and then nothing of the quality is served."
        ),
    )
    generated_from = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="generated_qualities",
        help_text="Set on a quality the server made by transcoding another quality's tracks: that source quality.",
    )
    generated_bitrate_kbps = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="MP3 bitrate of a generated quality's tracks."
    )

    class Meta:
        verbose_name_plural = "recitation qualities"
        constraints = [
            models.UniqueConstraint(fields=["asset", "slug"], name="quality_unique_slug_per_asset"),
            models.UniqueConstraint(
                fields=["asset"],
                condition=models.Q(is_default=True),
                name="quality_one_default_per_asset",
            ),
            models.UniqueConstraint(
                fields=["generated_from", "generated_bitrate_kbps"],
                condition=models.Q(generated_from__isnull=False),
                name="quality_one_generated_per_source_bitrate",
            ),
        ]
        indexes = [
            models.Index(fields=["asset", "slug"]),
        ]

    def __str__(self) -> str:
        return f"RecitationQuality(asset={self.asset_id}, name={self.name})"

    def save(self, *args, **kwargs) -> None:
        if not self.slug:
            base_slug = slugify_name(self.name_en, self.name_ar) or self.DEFAULT_SLUG
            slug = base_slug
            counter = 1
            while self.__class__.objects.filter(asset_id=self.asset_id, slug=slug).exclude(pk=self.pk).exists():
                slug = f"{base_slug[:40]}-{counter}"
                counter += 1
            self.slug = slug
        super().save(*args, **kwargs)


class RecitationSurahTrack(DeleteFilesOnDeleteMixin, BaseModel):
    """Audio track per-surah for a recitation Asset"""

    # A draft row, the published row and recitation versions share audio files (B40), so
    # deleting one row must not delete its file: a post_delete receiver hands the names to
    # the reference-checked cleanup task instead.
    shared_file_fields = ("audio_file", "waveform_peaks")

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    asset = models.ForeignKey(
        Asset,
        on_delete=models.CASCADE,
        related_name="recitation_tracks",
        help_text="Parent Asset representing the recitation set",
    )

    quality = models.ForeignKey(
        RecitationQuality,
        on_delete=models.CASCADE,
        related_name="tracks",
        help_text="Quality (variant) this track belongs to",
    )
    surah_number = models.PositiveSmallIntegerField(
        help_text="Surah number (1..114)",
        validators=[MinValueValidator(1), MaxValueValidator(114)],
    )
    audio_file = models.FileField(
        upload_to=upload_to_recitation_surah_track_files,
        validators=[FileExtensionValidator(allowed_extensions=["mp3"])],
        help_text="Per-surah audio file (MP3)",
    )
    original_filename = models.CharField(
        max_length=512,
        null=True,
        blank=True,
        help_text="Original filename provided at upload time (for audit/debugging; not used as storage key)",
    )
    duration_ms = models.PositiveIntegerField(
        default=0,
        help_text="Audio track duration in milliseconds (auto-calculated upon uploading file)",
    )
    size_bytes = models.PositiveBigIntegerField(
        default=0, help_text="Audio file size in bytes (auto-calculated upon uploading file)"
    )
    upload_finished_at = models.DateTimeField(null=True, blank=True, help_text="When audio file upload was completed")
    waveform_peaks = models.FileField(
        upload_to=upload_to_recitation_track_waveform_peaks,
        blank=True,
        default="",
        help_text=(
            "Precomputed waveform for the timestamp editor: signed 8-bit min/max pairs, "
            "WAVEFORM_PEAKS_PER_SECOND buckets per second. Empty until compute_track_waveform_peaks_task runs."
        ),
    )
    # Audio file fields of Marqoom Audio v0.1 (filled by the quality-generation job).
    bitrate_kbps = models.PositiveIntegerField(null=True, blank=True, help_text="Audio bitrate in kbps")
    sha256 = models.CharField(max_length=64, blank=True, default="", help_text="Lowercase SHA-256 of the audio file")
    sample_rate_hz = models.PositiveIntegerField(null=True, blank=True, help_text="Sample rate in Hz")
    channels = models.PositiveSmallIntegerField(null=True, blank=True, help_text="Number of audio channels")

    class GenerationStatus(models.TextChoices):
        NONE = "", _("Not requested")
        PENDING = "pending", _("Pending")
        RUNNING = "running", _("Generating")
        DONE = "done", _("Done")
        SKIPPED = "skipped", _("Nothing to generate")
        FAILED = "failed", _("Failed")

    generated_from = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="generated_tracks",
        help_text="Set on a track the server transcoded from another track: that source track.",
    )
    timing_offset_ms = models.IntegerField(
        default=0,
        help_text=(
            "Generated tracks: measured shift of the audio against the source (encoder padding). "
            "The source's timings are copied with this offset added."
        ),
    )
    copied_timings_fingerprint = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text=(
            "Generated tracks: timing fingerprint of the source when its timings were last copied here "
            "('' for no timings, null if never), so freezing a version can tell a missed timing sync."
        ),
    )
    generation_status = models.CharField(
        max_length=10,
        choices=GenerationStatus.choices,
        default=GenerationStatus.NONE,
        blank=True,
        help_text="Source tracks: state of the job that makes the lower-bitrate copies.",
    )
    generation_bitrates_kbps = models.JSONField(
        default=list, blank=True, help_text="Source tracks: the bitrates (kbps) asked for at upload."
    )
    generation_error = models.CharField(
        max_length=500,
        blank=True,
        default="",
        help_text=(
            "Source tracks: error code of the last failed generation (e.g. transcode_failed); "
            "the portal shows it as a message naming the surah."
        ),
    )

    is_published = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "False: the quality's draft, which every portal tool edits and nothing serves. "
            "True: a track of the quality's published version, the only rows consumers read (B40)."
        ),
    )

    class Meta:
        # Uniqueness is per quality, not per asset: an asset may publish the same surah
        # once in each of its variants (clear, with echo, 128kbps, ...). A surah has at most
        # one draft row and one published row per quality.
        constraints = [
            models.UniqueConstraint(
                fields=["quality", "surah_number", "is_published"], name="unique_track_per_quality_surah_state"
            )
        ]
        indexes = [
            models.Index(fields=["quality", "surah_number"]),
            models.Index(fields=["asset", "surah_number"]),
        ]

    def __str__(self) -> str:
        return f"RecitationSurahTrack(asset={self.asset_id}, quality={self.quality_id}, surah={self.surah_number})"

    def save(self, *args, **kwargs) -> None:
        # No quality named: fall back to the asset's default variant, mirroring what the
        # APIs do when a caller omits ?quality. Keeps callers that predate qualities working.
        if not self.quality_id and self.asset_id:
            default_quality = RecitationQuality.objects.filter(asset_id=self.asset_id, is_default=True).first()
            if default_quality is None:
                raise ValueError(f"Asset {self.asset_id} has no default RecitationQuality to place this track in.")
            self.quality_id = default_quality.id

        # A track must never end up under a quality belonging to a different Asset: asset is
        # kept denormalized here (queries scope by asset__publisher), so the two must agree.
        if self.quality_id and self.quality.asset_id != self.asset_id:
            raise ValueError(
                f"RecitationSurahTrack.quality belongs to asset {self.quality.asset_id}, "
                f"but the track is assigned to asset {self.asset_id}."
            )

        # Auto-compute duration and size when an MP3 file is present. And set the original filename for admin/manual uploads.
        if self.audio_file:
            if not self.size_bytes:
                try:
                    self.size_bytes = int(getattr(self.audio_file, "size", 0) or 0)
                except Exception as e:
                    logger.warning(f"Failed to get file size for RecitationSurahTrack: {e}")
                    self.size_bytes = 0

            if not self.duration_ms:
                self.duration_ms = get_mp3_duration_ms(self.audio_file)

            # Preserve the original uploaded filename (admin/manual uploads), without coupling storage keys to user input.
            # For direct-to-R2 upload this is set explicitly by the upload service.
            if not self.original_filename:
                self.original_filename = self.audio_file.name

        super().save(*args, **kwargs)


class RecitationAyahTiming(DeleteFilesOnDeleteMixin, BaseModel):
    """Timing information and sliced audio reference per-ayah within a RecitationSurahTrack.

    ``audio_file`` and ``size_bytes`` are populated by the slicing pipeline task
    (slice_recitation_track_task) after each successful per-ayah ffmpeg slice and
    R2 upload. They remain null/0 for tracks that have not yet been sliced.
    ``DeleteFilesOnDeleteMixin`` ensures the sliced MP3 is removed from storage
    when this row is deleted.
    """

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    track = models.ForeignKey(RecitationSurahTrack, on_delete=models.CASCADE, related_name="ayah_timings")

    ayah_key = models.CharField(max_length=20, help_text='Format "surah_number:ayah_number" e.g. "2:255"')
    start_ms = models.PositiveIntegerField(help_text="Start offset in milliseconds")
    end_ms = models.PositiveIntegerField(help_text="End offset in milliseconds")
    duration_ms = models.PositiveIntegerField(
        default=0, help_text="Duration in milliseconds (auto-calculated as end_ms - start_ms)"
    )
    audio_file = models.FileField(
        upload_to=upload_to_recitation_ayah_audio,
        null=True,
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["mp3"])],
        help_text="Sliced per-ayah audio file (MP3); populated by the slicing pipeline.",
    )
    size_bytes = models.PositiveBigIntegerField(
        default=0,
        help_text="Sliced audio file size in bytes (auto-calculated on save when audio_file is present).",
    )

    class ReviewStatus(models.TextChoices):
        UNREVIEWED = "unreviewed", _("Unreviewed")
        APPROVED = "approved", _("Approved")
        FLAGGED = "flagged", _("Flagged")

    review_status = models.CharField(
        max_length=16,
        choices=ReviewStatus.choices,
        default=ReviewStatus.UNREVIEWED,
        help_text="Review state set in the portal timing editor; a changed timing goes back to unreviewed.",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="Who last approved or flagged this timing.",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, help_text="When the timing was last approved or flagged.")
    confidence = models.FloatField(
        null=True, blank=True, help_text="Aligner confidence for this ayah (0..1), when the timing file gives one."
    )

    class Meta:
        unique_together = [["track", "ayah_key"]]
        indexes = [models.Index(fields=["track", "review_status"])]

    def __str__(self) -> str:
        return f"RecitationAyahTiming(track={self.track_id}, ayah_key={self.ayah_key})"

    def save(self, *args, **kwargs) -> None:
        # Auto compute ayah duration
        try:
            self.duration_ms = max(0, int(self.end_ms) - int(self.start_ms))
        except Exception as e:
            logger.warning(f"Failed to compute ayah duration for {self.ayah_key}: {e}")
            self.duration_ms = 0

        # Auto compute size_bytes from the sliced audio file when present.
        # Mirrors the pattern used by RecitationSurahTrack.save(): only set when
        # the value is not already known, so an explicit assignment by the slicer
        # (which has the exact stat() byte count) is never overwritten.
        if self.audio_file and not self.size_bytes:
            try:
                self.size_bytes = int(getattr(self.audio_file, "size", 0) or 0)
            except Exception as e:
                logger.warning(f"Failed to get file size for RecitationAyahTiming {self.ayah_key}: {e}")
                self.size_bytes = 0

        super().save(*args, **kwargs)


class RecitationWordTiming(BaseModel):
    """Timing of one recited word within an ayah of a RecitationSurahTrack.

    ``order`` is the word's place in what was recited (repetitions included), so a reciter who
    stops and restarts (``repetition_type`` ``waqf_ibtida``) has the restarted words again with
    later orders. ``position`` is the word's place in the ayah's text when known. No history:
    a full recitation has ~77k of these and uploads replace them wholesale.
    """

    track = models.ForeignKey(RecitationSurahTrack, on_delete=models.CASCADE, related_name="word_timings")
    ayah_key = models.CharField(max_length=20, help_text='Format "surah_number:ayah_number" e.g. "2:255"')
    order = models.PositiveSmallIntegerField(help_text="1-based place in the recited sequence of the ayah")
    position = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="1-based word position in the ayah's text, when known"
    )
    text = models.CharField(max_length=100, blank=True, default="")
    start_ms = models.PositiveIntegerField(help_text="Start offset in milliseconds")
    end_ms = models.PositiveIntegerField(help_text="End offset in milliseconds")
    confidence = models.FloatField(null=True, blank=True, help_text="Aligner confidence (0..1)")
    repetition_type = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text='Why the word is recited again, e.g. "waqf_ibtida"; empty if not',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["track", "ayah_key", "order"], name="unique_word_timing_per_track_ayah_order"
            )
        ]
        indexes = [models.Index(fields=["track", "ayah_key"])]

    def __str__(self) -> str:
        return f"RecitationWordTiming(track={self.track_id}, ayah_key={self.ayah_key}, order={self.order})"


class RecitationSentenceTiming(BaseModel):
    """Timing of one sentence (a breath group: what is recited between two pauses) of a track.

    Usually part of one ayah; ``start_ayah``/``end_ayah`` allow one that runs across ayahs.
    No history, for the same reason as RecitationWordTiming.
    """

    track = models.ForeignKey(RecitationSurahTrack, on_delete=models.CASCADE, related_name="sentence_timings")
    index = models.PositiveSmallIntegerField(help_text="1-based order of the sentence in the track")
    start_ayah = models.PositiveSmallIntegerField(help_text="Ayah number the sentence starts in")
    end_ayah = models.PositiveSmallIntegerField(help_text="Ayah number the sentence ends in")
    text = models.TextField(blank=True, default="")
    start_ms = models.PositiveIntegerField(help_text="Start offset in milliseconds")
    end_ms = models.PositiveIntegerField(help_text="End offset in milliseconds")
    confidence = models.FloatField(null=True, blank=True, help_text="Aligner confidence (0..1)")
    repetition_type = models.CharField(
        max_length=20,
        blank=True,
        default="",
        help_text='Why the sentence is recited again, e.g. "waqf_ibtida"; empty if not',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["track", "index"], name="unique_sentence_timing_per_track_index")
        ]

    def __str__(self) -> str:
        return f"RecitationSentenceTiming(track={self.track_id}, index={self.index})"


class RecitationTimingSource(BaseModel):
    """Where a track's timings came from: the uploaded alignment file's Marqoom metadata.

    ``audio_sha256`` binds the timings to the exact audio file they were aligned against
    (Marqoom Audio Data v0.1); the rest is provenance. One row per track, replaced by each
    upload and dropped with the track's timings. Old (v1) files carry no metadata, so their
    rows keep only what the file has. ``method`` turns ``tool+manual`` once the timings are
    edited in the portal, as Munajjam's own editor does.
    """

    track = models.OneToOneField(RecitationSurahTrack, on_delete=models.CASCADE, related_name="timing_source")
    format_version = models.PositiveSmallIntegerField(default=1, help_text="Munajjam export format version")
    audio_sha256 = models.CharField(
        max_length=64, blank=True, default="", help_text="SHA-256 of the audio file the timings were aligned against"
    )
    audio_file = models.CharField(max_length=512, blank=True, default="", help_text="Aligned audio filename")
    reciter_code = models.CharField(max_length=100, blank=True, default="", help_text="Marqoom reciter code")
    riwayah = models.CharField(
        max_length=50, blank=True, default="", help_text='Marqoom riwayah code, e.g. "hafs_an_asim"'
    )
    ayah_numbering_system = models.CharField(max_length=30, blank=True, default="", help_text='e.g. "kufi"')
    made_by = models.CharField(max_length=100, blank=True, default="", help_text='Timing producer, e.g. "munajjam"')
    method = models.CharField(max_length=30, blank=True, default="", help_text='"tool" or "tool+manual"')
    alignment_engine = models.CharField(max_length=50, blank=True, default="")

    def __str__(self) -> str:
        return f"RecitationTimingSource(track={self.track_id}, made_by={self.made_by}, method={self.method})"


class RecitationTimingSnapshot(BaseModel):
    """The timings of one surah track, frozen for recitation versions.

    Content-addressed: ``fingerprint`` is the sha256 of the canonical ``data`` JSON, so a
    surah whose timings did not change between versions is stored once. ``data`` holds
    ``ayahs`` / ``words`` / ``sentences`` (lists of rows) and ``source`` (the Marqoom timing
    metadata, or null). Review state is editorial and not part of it.
    """

    fingerprint = models.CharField(max_length=64, unique=True, help_text="sha256 of the canonical timing JSON")
    data = models.JSONField(help_text="Frozen ayah, word and sentence timings plus the timing source")
    ayah_count = models.PositiveIntegerField(default=0)
    word_count = models.PositiveIntegerField(default=0)
    sentence_count = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return f"RecitationTimingSnapshot({self.fingerprint[:12]})"


class RecitationVersionTrack(BaseModel):
    """One surah of a recitation version: its audio file and timings as they were frozen.

    ``audio_name`` is the storage name of the uploaded file. No writer overwrites a track file
    in place (draft uploads get a unique key), so the name alone identifies the audio, and a
    file is deleted only when no draft row, published row or version track names it.
    """

    version = models.ForeignKey(AssetVersion, on_delete=models.CASCADE, related_name="recitation_tracks")
    surah_number = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(114)])
    audio_name = models.CharField(max_length=512, help_text="Storage name of the audio file")
    size_bytes = models.PositiveBigIntegerField(default=0)
    duration_ms = models.PositiveIntegerField(default=0)
    original_filename = models.CharField(max_length=512, blank=True, default="")
    timings = models.ForeignKey(
        RecitationTimingSnapshot,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="version_tracks",
        help_text="Frozen timings; empty when the surah had none",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["version", "surah_number"], name="unique_surah_per_recitation_version")
        ]
        indexes = [models.Index(fields=["audio_name"])]

    def __str__(self) -> str:
        return f"RecitationVersionTrack(version={self.version_id}, surah={self.surah_number})"


class ContentIssueReport(BaseModel):
    """Issue reports for Assets."""

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    class StatusChoice(models.TextChoices):

        PENDING = "pending", _("Pending")
        UNDER_REVIEW = "under_review", _("Under Review")
        RESOLVED = "resolved", _("Resolved")
        DISMISSED = "dismissed", _("Dismissed")

    reporter = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="content_issue_reports",
        help_text="User who reported the issue; empty for a report sent by an app through the public API",
        null=True,
        blank=True,
    )

    source_app = models.ForeignKey(
        "usage_tracking.UsageApp",
        on_delete=models.SET_NULL,
        related_name="issue_reports",
        help_text="App (API key) that sent the report through the public API on behalf of one of its users",
        null=True,
        blank=True,
    )

    contact_email = models.EmailField(
        blank=True,
        default="",
        help_text="Optional address the app's end user left for replies; replies to an app report go here",
    )

    asset = models.ForeignKey(
        "content.Asset",
        on_delete=models.CASCADE,
        related_name="issue_reports",
        help_text="Asset being reported",
        blank=True,
        null=True,
    )

    description = models.TextField(
        help_text="Description of the issue (10-2000 characters)",
    )

    context = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Where in the asset the issue is, by category: {surah, ayah} for recitations and text assets, "
            "{page} for mushafs, {page, glyph} for fonts. Validated by apps.content.services.issue_context."
        ),
    )

    status = models.CharField(
        max_length=20,
        choices=StatusChoice,
        default=StatusChoice.PENDING,
        help_text="Current status of the issue report",
    )

    class Meta:
        verbose_name = "Content Issue Report"
        verbose_name_plural = "Content Issue Reports"
        indexes = [
            models.Index(fields=["asset"]),
            models.Index(fields=["reporter", "status"]),
            models.Index(fields=["status", "created_at"]),
        ]

    def __str__(self) -> str:
        return (
            f"ContentIssueReport(reporter={self.reporter_id}, source_app={self.source_app_id}, "
            f"asset={self.asset_id}, status={self.status})"
        )

    @property
    def asset_name(self) -> str:
        return self.asset.name

    @property
    def reply_email(self) -> str:
        """Where replies and status changes are emailed: the reporter's account, else the app user's address."""
        if self.reporter_id is not None:
            return self.reporter.email or ""
        return self.contact_email

    @property
    def asset_category(self) -> str | None:
        return self.asset.category if self.asset else None

    @property
    def asset_template(self) -> str | None:
        """The asset's row template (text assets), which narrows the shape of ``context``."""
        return self.asset.template if self.asset else None

    @property
    def context_label(self) -> str:
        """The context in words, e.g. "Al-Baqarah 2:255" or "Page 12"; empty when there is none."""
        from apps.content.services.issue_context import format_issue_context

        return format_issue_context(self.context)

    def clean(self):
        """Validate the model before saving"""
        from django.core.exceptions import ValidationError

        # Validate description length
        if self.description:
            if len(self.description) < 10:
                raise ValidationError({"description": _("Description must be at least 10 characters long.")})
            if len(self.description) > 2000:
                raise ValidationError({"description": _("Description cannot exceed 2000 characters.")})

    def save(self, *args, **kwargs) -> None:
        self.full_clean()
        super().save(*args, **kwargs)


class ContentIssueReportComment(BaseModel):
    """A message on an issue report's thread; publisher members reach the reporter this way, by email."""

    report = models.ForeignKey(
        ContentIssueReport,
        on_delete=models.CASCADE,
        related_name="comments",
        help_text="Issue report the comment is on",
    )
    author = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="content_issue_report_comments",
        help_text="User who wrote the comment; kept empty when the account is deleted so the thread survives",
    )
    body = models.TextField(help_text="Comment text (1-2000 characters)")

    class Meta:
        verbose_name = "Content Issue Report Comment"
        verbose_name_plural = "Content Issue Report Comments"
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["report", "created_at"])]

    def __str__(self) -> str:
        return f"ContentIssueReportComment(report={self.report_id}, author={self.author_id})"


class EditorialRecommendation(BaseModel):
    """Admin-curated collection of assets for a featured spotlight (e.g. Ramadan, Hajj).

    Served by GET /recommendations/editorial/ (apps.content.services.recommendations)
    while ``is_active`` and within [starts_at, ends_at] -- both bounds are optional, so
    a collection can be always-on or scheduled ahead of time and left to auto-expire.
    """

    title = models.CharField(max_length=255, help_text="Collection title, e.g. 'Ramadan Recitations'")
    description = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True, help_text="Whether this collection is eligible to be served")
    starts_at = models.DateTimeField(null=True, blank=True, help_text="Optional start of the active window")
    ends_at = models.DateTimeField(null=True, blank=True, help_text="Optional end of the active window")

    assets = models.ManyToManyField(
        Asset,
        through="EditorialRecommendationAsset",
        related_name="editorial_recommendations",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"EditorialRecommendation({self.title})"


class EditorialRecommendationAsset(BaseModel):
    """One asset's position within an EditorialRecommendation collection."""

    history = HistoricalRecords(
        app="simple_history",
        use_base_model_db=False,
        history_user_id_field=models.BigIntegerField(null=True),
    )

    recommendation = models.ForeignKey(
        EditorialRecommendation,
        on_delete=models.CASCADE,
        related_name="recommendation_assets",
    )
    asset = models.ForeignKey(
        Asset,
        on_delete=models.CASCADE,
        related_name="editorial_recommendation_assets",
    )
    position = models.PositiveIntegerField(default=1, help_text="Display order within the collection")

    class Meta:
        unique_together = [["recommendation", "asset"]]
        ordering = ["position"]

    def __str__(self) -> str:
        return f"EditorialRecommendationAsset(recommendation={self.recommendation_id}, asset={self.asset_id})"


class StorageDeletion(BaseModel):
    """A storage file to delete once ``delete_after`` has passed (B40-245).

    Ayah slices replaced by a publish (or a re-slice) stay downloadable for a while, so apps
    holding their URLs keep playing. ``delete_expired_storage_files_task`` then deletes those
    that no row names any more; a name that is in use again is only forgotten.
    """

    name = models.CharField(max_length=1024, unique=True, help_text="Storage name of the file")
    delete_after = models.DateTimeField(db_index=True, help_text="When the file may be deleted")

    class Meta:
        verbose_name = "Storage deletion"
        verbose_name_plural = "Storage deletions"

    def __str__(self) -> str:
        return f"StorageDeletion({self.name}, after {self.delete_after:%Y-%m-%d})"
