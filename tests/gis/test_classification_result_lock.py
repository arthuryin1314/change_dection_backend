import subprocess
import sys
import threading

from utils.gis.classification_result_lock import classification_result_lock


def test_result_lock_serializes_rebuilders(tmp_path):
    result_directory = tmp_path / "result-1"
    result_directory.mkdir()
    entered = threading.Event()

    def wait_for_lock():
        with classification_result_lock(result_directory):
            entered.set()

    with classification_result_lock(result_directory):
        worker = threading.Thread(target=wait_for_lock)
        worker.start()
        assert entered.wait(0.1) is False

    worker.join(timeout=2)
    assert entered.is_set()
    assert worker.is_alive() is False


def test_web_and_worker_share_reads_but_exclude_replacement(tmp_path):
    result_directory = tmp_path / "result"
    worker = """
import sys
from utils.gis.classification_result_lock import classification_result_lock

for mode in sys.argv[2:]:
    try:
        with classification_result_lock(sys.argv[1], shared=mode == "read", timeout_seconds=0):
            print("acquired")
    except TimeoutError:
        print("busy")
"""

    def try_in_worker(*modes: str) -> list[str]:
        completed = subprocess.run(
            [sys.executable, "-c", worker, str(result_directory), *modes],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return completed.stdout.splitlines()

    with classification_result_lock(result_directory, shared=True):
        assert try_in_worker("read", "write") == ["acquired", "busy"]
    with classification_result_lock(result_directory):
        assert try_in_worker("read", "write") == ["busy", "busy"]
    assert try_in_worker("write") == ["acquired"]
