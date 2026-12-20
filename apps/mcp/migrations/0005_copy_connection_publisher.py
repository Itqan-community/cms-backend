from django.db import migrations


def copy_connection_publisher(apps, schema_editor):
    """Each existing connection's single publisher becomes its one grant row."""
    McpConnection = apps.get_model("mcp", "McpConnection")
    McpConnectionPublisher = apps.get_model("mcp", "McpConnectionPublisher")
    McpConnectionPublisher.objects.bulk_create(
        [
            McpConnectionPublisher(connection_id=connection_id, publisher_id=publisher_id)
            for connection_id, publisher_id in McpConnection.objects.filter(publisher__isnull=False).values_list(
                "pk", "publisher_id"
            )
        ],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [("mcp", "0004_connection_publishers")]

    operations = [migrations.RunPython(copy_connection_publisher, migrations.RunPython.noop)]
