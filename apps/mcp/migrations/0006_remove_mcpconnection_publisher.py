"""Retire ``McpConnection.publisher`` from the model, keeping its column for one more release.

Deploys migrate while the previous release's web still serves requests (``.github/workflows/ci-cd.yml``), and
that web reads and writes ``publisher_id``. So the column stays, nullable since 0004, and only its foreign-key
constraint goes: with the field gone from the model, deleting a publisher no longer clears or cascades it, and a
constraint would refuse that delete. A later release drops the column (TODO.md, C21 follow-up).

That web also keeps approving connections until it stops, after 0005 copied the grants. A trigger gives every
row inserted with ``publisher_id`` (only the previous release writes it) the matching grant row, so those
connections work once this release serves them. Rows that web inserted between 0005's copy and the trigger get
theirs from a catch-up copy in the same transaction: ``CREATE TRIGGER`` locks the table against inserts until
this migration commits, so every insert is either seen by the catch-up or fires the trigger. The later release
drops the trigger with the column.

Rollback: before the constraint comes back, ids of publishers deleted since are set to NULL, so it can be added;
0005's reverse then writes each connection's publisher again.
"""

import django.db.models.deletion
from django.db import migrations, models

CREATE_LEGACY_GRANT_TRIGGER = """
    CREATE FUNCTION mcp_connection_legacy_grant() RETURNS trigger AS $$
    BEGIN
        INSERT INTO mcp_mcpconnectionpublisher (connection_id, publisher_id)
        VALUES (NEW.id, NEW.publisher_id)
        ON CONFLICT DO NOTHING;
        RETURN NEW;
    END
    $$ LANGUAGE plpgsql;

    CREATE TRIGGER mcp_connection_legacy_grant
        AFTER INSERT ON mcp_mcpconnection
        FOR EACH ROW WHEN (NEW.publisher_id IS NOT NULL)
        EXECUTE FUNCTION mcp_connection_legacy_grant();
"""

# Inserts committed between 0005 and the trigger: give each its grant (copies already made are skipped).
CATCH_UP_LEGACY_GRANTS = """
    INSERT INTO mcp_mcpconnectionpublisher (connection_id, publisher_id)
    SELECT id, publisher_id FROM mcp_mcpconnection WHERE publisher_id IS NOT NULL
    ON CONFLICT DO NOTHING
"""

DROP_LEGACY_GRANT_TRIGGER = """
    DROP TRIGGER IF EXISTS mcp_connection_legacy_grant ON mcp_mcpconnection;
    DROP FUNCTION IF EXISTS mcp_connection_legacy_grant();
"""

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
                migrations.RunSQL(CREATE_LEGACY_GRANT_TRIGGER, reverse_sql=DROP_LEGACY_GRANT_TRIGGER),
                migrations.RunSQL(CATCH_UP_LEGACY_GRANTS, reverse_sql=migrations.RunSQL.noop),
                # Runs first on rollback, before the constraint is added back.
                migrations.RunSQL(migrations.RunSQL.noop, reverse_sql=CLEAR_DELETED_PUBLISHERS),
            ],
            state_operations=[
                migrations.RemoveField(model_name="mcpconnection", name="publisher"),
            ],
        ),
    ]
