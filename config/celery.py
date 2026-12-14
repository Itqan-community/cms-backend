"""
Celery configuration for Itqan CMS
"""

from datetime import timedelta
import os

from celery import Celery
from celery.schedules import crontab

# Set default Django settings module
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

# Create Celery app
app = Celery("itqan_cms")

# Configure Celery using Django settings
app.config_from_object("django.conf:settings", namespace="CELERY")

# Auto-discover tasks from all Django apps
app.autodiscover_tasks()

from celery.signals import task_prerun  # noqa: E402
from django.conf import settings  # noqa: E402

from apps.core.celery_db import reset_stuck_transactions_before_task  # noqa: E402

# Connected before Celery's own Django fixup (installed at worker start), so a connection left
# inside a transaction by an interrupted task is dropped before the fixup closes connections.
task_prerun.connect(reset_stuck_transactions_before_task, weak=False)

# Periodic tasks (active entries only - commented-out licensing tasks removed)
app.conf.beat_schedule = {
    "cleanup-stuck-multipart-uploads": {
        "task": "apps.content.tasks.cleanup_stuck_multipart_uploads_task",
        "schedule": crontab(minute=0, hour="*/4"),
    },
    "expire-publisher-member-invitations": {
        "task": "apps.publishers.tasks.expire_publisher_member_invitations",
        "schedule": crontab(minute=0, hour=0),
    },
    "import-logpush": {
        "task": "apps.usage_tracking.tasks.import_logpush_task",
        # Minute 10: Logpush delivers within minutes; offset from the other usage jobs.
        "schedule": crontab(minute=10),
    },
    "fold-in-django-events": {
        "task": "apps.usage_tracking.tasks.fold_in_django_events_task",
        "schedule": crontab(minute=15),
    },
    "reconcile-r2-reads": {
        "task": "apps.usage_tracking.tasks.reconcile_r2_reads_task",
        "schedule": crontab(minute=40),
    },
    "usage-maintenance": {
        "task": "apps.usage_tracking.tasks.usage_maintenance_task",
        "schedule": crontab(minute=30, hour=3),
    },
    # B43: generation jobs whose message was lost (the web process died before queuing it).
    "requeue-lost-generation-jobs": {
        "task": "apps.content.tasks.requeue_lost_generation_jobs_task",
        "schedule": timedelta(minutes=15),
    },
    # B40-245: replaced ayah slices are kept 15 days, then deleted if unused.
    "delete-expired-storage-files": {
        "task": "apps.content.tasks.delete_expired_storage_files_task",
        "schedule": crontab(minute=45, hour=3),
    },
    "notify-publishers-pending-access-requests": {
        "task": "apps.content.tasks.notify_publishers_pending_access_requests",
        "schedule": crontab(minute=0, hour=settings.PENDING_ACCESS_REQUEST_NOTIFICATION_HOUR),
    },
    "compute-similar-recommendations": {
        "task": "apps.content.tasks.compute_similar_recommendations_task",
        "schedule": crontab(minute=0, hour=2),
    },
    "compute-trending-recommendations": {
        "task": "apps.content.tasks.compute_trending_recommendations_task",
        "schedule": timedelta(minutes=15),
    },
    "compute-personalized-recommendations": {
        "task": "apps.content.tasks.compute_personalized_recommendations_task",
        "schedule": crontab(minute=15, hour=2),
    },
    # Daily at 04:20 (Asia/Riyadh): MCP connections unused for MCP_CONNECTION_IDLE_DAYS are revoked.
    "revoke-idle-mcp-connections": {
        "task": "apps.mcp.tasks.revoke_idle_connections",
        "schedule": crontab(minute=20, hour=4),
    },
    # Scheduled weekly on Friday dawn at 04:00 (Asia/Riyadh timezone / 01:00 UTC)
    "prune-audit-history": {
        "task": "apps.core.tasks.prune_audit_history_task",
        "schedule": crontab(minute=0, hour=4, day_of_week=5),
    },
    # Scheduled weekly on Friday dawn at 04:30 (Asia/Riyadh timezone / 01:30 UTC)
    "clean-duplicate-history": {
        "task": "apps.core.tasks.clean_duplicate_history_task",
        "schedule": crontab(minute=30, hour=4, day_of_week=5),
    },
}


@app.task(bind=True)
def debug_task(self):
    """Debug task for testing Celery connectivity"""
    print(f"Request: {self.request!r}")
