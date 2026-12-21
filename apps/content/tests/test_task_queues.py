from __future__ import annotations

from django.conf import settings

from apps.content.tasks import (
    compute_track_waveform_peaks_task,
    create_usage_event_task,
    generate_track_qualities_task,
    send_issue_status_update_email,
    slice_all_recitation_tracks_task,
    slice_recitation_track_task,
)
from apps.core.tests.base import BaseTestCase
from config.celery import app


def queue_of(task_name: str) -> str:
    return app.amqp.router.route({}, task_name)["queue"].name


class TestTaskQueues(BaseTestCase):
    def test_route_where_media_task_should_use_media_queue(self) -> None:
        # Arrange
        media_tasks = [compute_track_waveform_peaks_task.name, slice_recitation_track_task.name]

        # Act
        queues = {name: queue_of(name) for name in media_tasks}

        # Assert
        self.assertEqual(dict.fromkeys(media_tasks, settings.RECITATION_MEDIA_QUEUE), queues)

    def test_route_where_quality_generation_should_use_transcode_queue(self) -> None:
        # Arrange
        name = generate_track_qualities_task.name

        # Act
        queue = queue_of(name)

        # Assert
        self.assertEqual(settings.RECITATION_TRANSCODE_QUEUE, queue)

    def test_route_where_short_or_beat_task_should_use_default_queue(self) -> None:
        # Arrange
        default_tasks = [
            create_usage_event_task.name,
            send_issue_status_update_email.name,
            slice_all_recitation_tracks_task.name,
            *(entry["task"] for entry in app.conf.beat_schedule.values()),
        ]

        # Act
        queues = {name: queue_of(name) for name in default_tasks}

        # Assert
        self.assertEqual(dict.fromkeys(default_tasks, app.conf.task_default_queue), queues)
