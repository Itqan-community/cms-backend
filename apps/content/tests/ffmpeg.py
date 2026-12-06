import subprocess
import sys

_real_run = subprocess.run

# The first three bytes of "الفاتحة" in UTF-8: a whole letter, then half of the next one.
# ffmpeg echoes file names and metadata into stderr, so Arabic text cut mid-character
# reaches Python's decoder (Sentry 165827707).
_NON_UTF8_STDERR_SCRIPT = "import sys; sys.stderr.buffer.write('الفاتحة'.encode()[:3]); sys.exit(1)"


def ffmpeg_failing_with_non_utf8_stderr(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """Stand-in for subprocess.run: a real process that fails and writes invalid UTF-8 to stderr.

    It keeps the caller's keyword arguments, so the caller's decoding settings are what is tested.
    """
    return _real_run([sys.executable, "-c", _NON_UTF8_STDERR_SCRIPT], **kwargs)
