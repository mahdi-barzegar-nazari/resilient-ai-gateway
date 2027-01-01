"""A few worker threads with ordered lanes.

Jobs with the same key run one at a time, in the order they were submitted; jobs with different keys run side by side.
The Bale adapter uses it so that one slow request does not hold up everything that arrives after it.
"""
import logging
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from utils.security import short_err

log = logging.getLogger(__name__)


class Lanes:
    def __init__(self, workers):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="lane")
        self._lock = threading.Lock()
        self._queues = {}   # key -> waiting jobs; a key is present while a worker is (or is about to be) on it

    def submit(self, key, job):
        """Run ``job()`` after every job submitted earlier with the same ``key``."""
        with self._lock:
            queue = self._queues.get(key)
            if queue is not None:
                queue.append(job)
                return
            self._queues[key] = deque([job])
        self._pool.submit(self._drain, key)

    def _drain(self, key):
        while True:
            with self._lock:
                if not self._queues[key]:
                    del self._queues[key]
                    return
                job = self._queues[key].popleft()
            try:
                job()
            except Exception as e:      # one bad job must not strand the rest of its lane
                log.error("Background job failed: %s", short_err(e))

    def shutdown(self):
        """Wait for everything submitted so far (tests)."""
        self._pool.shutdown(wait=True)
