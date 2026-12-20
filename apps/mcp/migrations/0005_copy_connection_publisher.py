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


def restore_connection_publisher(apps, schema_editor):
    """Rollback: the old model holds one publisher per connection.

    A connection with grant rows keeps its first linked publisher (lowest name, then id). A connection with no
    grant row is an "all publishers" connection, which the old model cannot express, so it is deleted (its token
    links cascade; McpToolCall.connection is SET_NULL, so audit rows survive).
    """
    McpConnection = apps.get_model("mcp", "McpConnection")
    McpConnectionPublisher = apps.get_model("mcp", "McpConnectionPublisher")
    first_by_connection = {}
    for connection_id, publisher_id in McpConnectionPublisher.objects.order_by(
        "publisher__name", "publisher_id"
    ).values_list("connection_id", "publisher_id"):
        first_by_connection.setdefault(connection_id, publisher_id)
    for connection_id, publisher_id in first_by_connection.items():
        McpConnection.objects.filter(pk=connection_id).update(publisher_id=publisher_id)
    McpConnection.objects.exclude(pk__in=first_by_connection).delete()


class Migration(migrations.Migration):
    dependencies = [("mcp", "0004_connection_publishers")]

    operations = [migrations.RunPython(copy_connection_publisher, restore_connection_publisher)]
