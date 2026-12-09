from django.core.files.uploadedfile import SimpleUploadedFile
from model_bakery import baker

from apps.content.models import Asset, AssetVersion, CategoryChoice, StatusChoice, VersionStateChoice
from apps.content.tests.publishing import publish
from apps.package_manager.models import Shelf
from apps.publishers.models import Publisher


def make_package(publisher: Publisher, slug: str, *, shelf: Shelf | None = None, versions=("1.0.0",)) -> Asset:
    """A READY mushaf with published, installable versions, on ``shelf`` when given."""
    asset = Asset.objects.create(
        status=StatusChoice.READY,
        name=slug.title(),
        slug=slug,
        publisher=publisher,
        category=CategoryChoice.MUSHAF,
        license="CC0",
        file_size="1 MB",
        format="pdf",
        description="desc",
        language="ar",
        shelf=shelf,
    )
    for name in versions:
        version = baker.make(AssetVersion, asset=asset, name=name, state=VersionStateChoice.PUBLISHED)
        version.file_url = SimpleUploadedFile(name=f"{slug}-{name}.pdf", content=b"x")
        version.save()
        publish(version)
    return asset
