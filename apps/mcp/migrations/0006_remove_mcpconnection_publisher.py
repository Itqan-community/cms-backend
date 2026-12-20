"""Retire ``McpConnection.publisher`` from the model, keeping its column for one more release.

Deploys migrate while the previous release's web still serves requests (``.github/workflows/ci-cd.yml``), and
that web reads and writes ``publisher_id``. So the column stays, nullable since 0004, and only its foreign-key
constraint goes: with the field gone from the model, deleting a publisher no longer clears or cascades it, and a
constraint would refuse that delete. A later release drops the column (TODO.md, C21 follow-up).

Rollback: before the constraint comes back, ids of publishers deleted since are set to NULL, so it can be added;
0005's reverse then writes each connection's publisher again.
"""

import django.db.models.deletion
from django.db import migrations, models

CLEAR_DELETED_PUBLISHERS = """
    UPDATE mcp_mcpconnection SET publisher_id = NULL
    WHERE publisher_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM publishers_publisher p WHERE p.id = mcp_mcpconnection.publisher_id)
"""


class Migration(migrations.Migration):
    dependencies = [
        ("mcp", "0005_copy_connection_publisher"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.AlterField(
                    model_name="mcpconnection",
                    name="publisher",
                    field=models.ForeignKey(
                        blank=True,
                        null=True,
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        related_name="mcp_connections",
                        to="publishers.publisher",
                    ),
                ),
                # Runs first on rollback, before the constraint is added back.
                migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=CLEAR_DELETED_PUBLISHERS),
            ],
            state_operations=[
                migrations.RemoveField(model_name="mcpconnection", name="publisher"),
            ],
        ),
    ]
