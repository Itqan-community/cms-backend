from django.db import migrations


class Migration(migrations.Migration):
    """Drop the history tables 0023 left behind once no running process has the models (A17)."""

    dependencies = [
        ("simple_history", "0023_remove_editorial_recommendations"),
    ]

    operations = [
        migrations.RunSQL(
            sql=[
                "DROP TABLE IF EXISTS simple_history_historicaleditorialrecommendationasset",
                "DROP TABLE IF EXISTS simple_history_historicaleditorialrecommendation",
            ],
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
