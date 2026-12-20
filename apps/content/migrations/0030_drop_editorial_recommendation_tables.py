from django.db import migrations


class Migration(migrations.Migration):
    """Drop the tables 0029 left behind once no running process has the models (A17)."""

    dependencies = [
        ("content", "0029_remove_editorial_recommendations"),
    ]

    operations = [
        migrations.RunSQL(
            sql=[
                "DROP TABLE IF EXISTS content_editorialrecommendationasset",
                "DROP TABLE IF EXISTS content_editorialrecommendation",
            ],
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
