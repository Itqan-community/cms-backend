import importlib

from django.apps import apps as global_apps
from django.contrib.auth.models import Group, Permission
from model_bakery import baker

from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import publisher_role
from apps.users.models import User

migration = importlib.import_module("apps.publishers.migrations.0010_grant_issue_report_permissions")

ISSUE_REPORT_PERMISSIONS = {
    PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS.value,
    PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS.value,
}


def _run() -> None:
    migration.grant_issue_report_permissions(global_apps, None)


def _codes(group: Group) -> set[str]:
    return set(group.permissions.values_list("codename", flat=True))


class GrantIssueReportPermissionsMigrationTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher)
        self.assigned = publisher_role(self.publisher, "Editors", PermissionChoice.PORTAL_READ_MUSHAF)
        self.unassigned = publisher_role(self.publisher, "Unused role")
        PublisherMember.objects.create(
            user=baker.make(User),
            publisher=self.publisher,
            group=self.assigned,
            status=PublisherMember.StatusChoice.ACTIVE,
        )

    def test_grant_issue_report_permissions_where_publisher_roles_exist_should_give_every_role_both(self):
        # Arrange & Act
        _run()

        # Assert
        self.assertEqual({"portal_read_mushaf"} | ISSUE_REPORT_PERMISSIONS, _codes(self.assigned))
        self.assertEqual(ISSUE_REPORT_PERMISSIONS, _codes(self.unassigned))

    def test_grant_issue_report_permissions_where_membership_uses_a_global_group_should_grant_it(self):
        # Arrange — a membership left on a shared group from before roles were per publisher
        legacy = Group.objects.create(name="Legacy shared role")
        PublisherMember.objects.create(
            user=baker.make(User), publisher=self.publisher, group=legacy, status=PublisherMember.StatusChoice.PENDING
        )

        # Act
        _run()

        # Assert
        self.assertEqual(ISSUE_REPORT_PERMISSIONS, _codes(legacy))

    def test_grant_issue_report_permissions_where_global_group_has_no_members_should_leave_it(self):
        # Arrange
        staff_only = Group.objects.create(name="Staff only")

        # Act
        _run()

        # Assert
        self.assertEqual(set(), _codes(staff_only))

    def test_grant_issue_report_permissions_where_permission_rows_are_missing_should_create_them(self):
        # Arrange — plain_permissions creates the rows only after migrate
        Permission.objects.filter(codename__in=ISSUE_REPORT_PERMISSIONS).delete()

        # Act
        _run()

        # Assert
        self.assertEqual(ISSUE_REPORT_PERMISSIONS, _codes(self.assigned) & ISSUE_REPORT_PERMISSIONS)
        self.assertEqual(2, Permission.objects.filter(codename__in=ISSUE_REPORT_PERMISSIONS).count())

    def test_grant_issue_report_permissions_where_run_twice_should_not_duplicate(self):
        # Arrange
        _run()

        # Act
        _run()

        # Assert
        self.assertEqual(2, self.assigned.permissions.filter(codename__in=ISSUE_REPORT_PERMISSIONS).count())
