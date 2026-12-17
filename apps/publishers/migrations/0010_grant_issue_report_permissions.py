"""Give every existing publisher role the two new issue-report permissions.

Until now any active member, whatever their role, could read a publisher's issue reports in the
portal and comment on them. Reading now needs ``portal_view_issue_reports`` and commenting needs
``portal_reply_issue_reports``, so every role that could do so gets both and nothing changes on
deploy. That is every publisher-owned role (``PublisherGroup``) plus any other group a membership
still points at. Global groups no membership uses are left alone: Itqan Internal is reset to every
permission after ``migrate``, and other global groups never reached the reports through a role.

The permission rows are created here when missing, since plain_permissions only syncs them after
``migrate``. The reverse is a no-op: with the permissions gone from the code, the next ``migrate``
deletes them (and their grants).
"""

from django.db import migrations

ISSUE_REPORT_PERMISSIONS = {
    "portal_view_issue_reports": "Portal - View Issue Reports",
    "portal_reply_issue_reports": "Portal - Reply to Issue Reports",
}


def grant_issue_report_permissions(apps, schema_editor):
    ContentType = apps.get_model("contenttypes", "ContentType")
    Group = apps.get_model("auth", "Group")
    Permission = apps.get_model("auth", "Permission")
    PublisherGroup = apps.get_model("publishers", "PublisherGroup")
    PublisherMember = apps.get_model("publishers", "PublisherMember")

    group_ids = set(PublisherGroup.objects.values_list("group_id", flat=True))
    group_ids |= set(PublisherMember.objects.values_list("group_id", flat=True))
    if not group_ids:
        return  # A new database: plain_permissions creates the permissions after migrating.

    content_type, _ = ContentType.objects.get_or_create(app_label="plain_permissions", model="permission")
    permissions = [
        Permission.objects.get_or_create(content_type=content_type, codename=codename, defaults={"name": name})[0]
        for codename, name in ISSUE_REPORT_PERMISSIONS.items()
    ]
    GroupLink = Group.permissions.through
    GroupLink.objects.bulk_create(
        [
            GroupLink(group_id=group_id, permission_id=permission.pk)
            for group_id in sorted(group_ids)
            for permission in permissions
        ],
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("publishers", "0009_publisher_inquiry"),
    ]

    operations = [
        migrations.RunPython(grant_issue_report_permissions, migrations.RunPython.noop),
    ]
