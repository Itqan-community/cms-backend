import json
from pathlib import Path
import subprocess
from unittest import mock

from apps.content.services.admin.audio_probe import probe_audio
from apps.core.tests.base import BaseTestCase


class ProbeAudioTest(BaseTestCase):
    @staticmethod
    def _probe(bit_rate: str):
        output = json.dumps({"streams": [{"bit_rate": bit_rate, "sample_rate": "44100", "channels": 2}]})
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout=output, stderr="")
        with mock.patch("apps.content.services.admin.audio_probe._run", return_value=completed):
            return probe_audio(Path("001.mp3"))

    def test_probe_audio_where_bitrate_rounds_to_zero_should_return_no_bitrate(self):
        # Act
        probe = self._probe("400")

        # Assert
        self.assertIsNone(probe.bitrate_kbps)

    def test_probe_audio_where_bitrate_measured_should_return_kbps(self):
        # Act
        probe = self._probe("128000")

        # Assert
        self.assertEqual(128, probe.bitrate_kbps)
