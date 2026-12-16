"""Test helpers for served recitation tracks (B40).

Consumers read only the rows of a quality's published version (``is_published=True``), and a
quality with no published version is treated as hidden. Tests of consumer surfaces create
their tracks through these helpers; portal tests keep creating plain (draft) tracks.
"""

from __future__ import annotations

from typing import Any

from django.db.models.signals import post_save
from django.utils import timezone
from model_bakery import baker

from apps.content.models import AssetVersion, RecitationQuality, RecitationSurahTrack, VersionStateChoice


def serve_quality(quality: RecitationQuality) -> RecitationQuality:
    """Give ``quality`` a published version (once), so consumer surfaces serve it."""
    if quality.published_version_id is None:
        version = AssetVersion.objects.create(
            asset_id=quality.asset_id,
            recitation_quality=quality,
            name="1.0",
            state=VersionStateChoice.PUBLISHED,
            first_published_at=timezone.now(),
        )
        RecitationQuality.objects.filter(pk=quality.pk).update(published_version=version)
        quality.published_version = version
    return quality


def served_track(**fields: Any) -> RecitationSurahTrack:
    """``RecitationSurahTrack.objects.create`` for a published row of a served quality."""
    track = RecitationSurahTrack.objects.create(is_published=True, **fields)
    serve_quality(track.quality)
    return track


def baker_served_track(**fields: Any) -> RecitationSurahTrack:
    """``baker.make(RecitationSurahTrack, ...)`` for a published row of a served quality."""
    track = baker.make(RecitationSurahTrack, is_published=True, **fields)
    serve_quality(track.quality)
    return track


class ServeNewRecitationsMixin:
    """For tests of consumer lists that aren't about publishing: every recitation quality the
    test creates gets a published version, so its recitation is listed (B40-248 hides
    recitations with nothing published)."""

    def setUp(self):
        super().setUp()
        post_save.connect(_serve_created_quality, sender=RecitationQuality, dispatch_uid="serve-new-recitations")
        self.addCleanup(post_save.disconnect, sender=RecitationQuality, dispatch_uid="serve-new-recitations")
        for quality in RecitationQuality.objects.filter(published_version__isnull=True):
            serve_quality(quality)


def _serve_created_quality(sender, instance: RecitationQuality, created: bool, raw: bool = False, **kwargs) -> None:
    if created and not raw:
        serve_quality(instance)
