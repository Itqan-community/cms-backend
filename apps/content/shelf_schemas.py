from ninja import Field, Schema


class AssetShelfOut(Schema):
    """The community shelf an asset is published on (see ``Shelf``)."""

    address: str = Field(..., description="`<owner>/<shelf>`; the CLI installs the asset as `<address>/<slug>`.")
    name: str
