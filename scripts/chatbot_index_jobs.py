"""Background indexing for the chatbot: one worker, one job at a time.

A single queue handles indexing and removal, so a repo that is switched off
while it is being indexed is removed after that run, never during it. State
is in memory only: every start indexes again (CHATBOT_INDEX_ON_START).
"""
import logging
import queue
import threading
import time

from scripts.github_app import GitHubAppError

log = logging.getLogger("chatbot")

CHECK_INTERVAL_SECONDS = 5 * 60


class IndexJobs:
    """reindex(repo_id) -> stats, remove(repo_id), enabled(repo_id) -> bool."""

    def __init__(self, reindex, remove, enabled, attempts: int = 5, first_delay: float = 5.0,
                 sleep=time.sleep, clock=time.time):
        self._reindex = reindex
        self._remove = remove
        self._enabled = enabled
        self._attempts = attempts
        self._first_delay = first_delay
        self._sleep = sleep
        self._clock = clock
        self._queue = queue.Queue()
        self._waiting = set()   # repos with an index job not yet started
        self._status = {}
        self._lock = threading.Lock()

    def enqueue(self, repo_id: str) -> None:
        with self._lock:
            if repo_id in self._waiting:
                return
            self._waiting.add(repo_id)
            self._status[repo_id] = {**self._status.get(repo_id, {}), "state": "queued"}
        self._queue.put(("index", repo_id))

    def discard(self, repo_id: str) -> None:
        """Deletes the repo's index, unless it is switched back on first."""
        self._queue.put(("remove", repo_id))

    def status(self, repo_id: str):
        with self._lock:
            status = self._status.get(repo_id)
            return dict(status) if status else None

    def run_next(self, block: bool = False) -> bool:
        """Runs one job. False when the queue is empty."""
        try:
            kind, repo_id = self._queue.get(block=block)
        except queue.Empty:
            return False
        if kind == "index":
            with self._lock:
                self._waiting.discard(repo_id)
            self._index(repo_id)
        else:
            self._discard(repo_id)
        return True

    def _set(self, repo_id: str, status) -> None:
        with self._lock:
            if status is None:
                self._status.pop(repo_id, None)
            else:
                self._status[repo_id] = status

    def _discard(self, repo_id: str) -> None:
        if self._enabled(repo_id):
            return
        try:
            self._remove(repo_id)
            log.info("removed the index of %s", repo_id)
        except Exception:
            log.exception("removing the index of %s failed", repo_id)
        self._set(repo_id, None)

    def _index(self, repo_id: str) -> None:
        # Qdrant may still be booting (compose's depends_on doesn't wait for
        # it to be ready), so failures are retried: 5, 10, 20, 40 s.
        delay = self._first_delay
        for attempt in range(1, self._attempts + 1):
            if not self._enabled(repo_id):
                self._set(repo_id, None)
                return
            self._set(repo_id, {"state": "indexing"})
            try:
                stats = self._reindex(repo_id)
                log.info("index %s finished: %s", repo_id, stats)
                self._set(repo_id, {"state": "ready", "files": stats.get("files_indexed"),
                                    "commit": stats.get("commit"), "at": self._clock()})
                return
            except Exception as e:
                # The App isn't installed on the repo: waiting won't help.
                if attempt == self._attempts or isinstance(e, GitHubAppError):
                    log.error("index %s failed after %d attempt(s): %s", repo_id, attempt, e)
                    self._set(repo_id, {"state": "failed", "error": type(e).__name__, "at": self._clock()})
                    return
                log.warning("index %s attempt %d failed (%s), retrying in %.0fs", repo_id, attempt, e, delay)
                self._sleep(delay)
                delay *= 2

    def queue_changed(self, repos, latest_commit, indexed_commit) -> list:
        """Queues every repo whose newest commit isn't the indexed one. Only
        repos with PR review on have a Jenkins job that reports merges, so
        this keeps the others current."""
        changed = []
        for repo_id in sorted(repos):
            status = self.status(repo_id)
            if status and status["state"] in ("queued", "indexing"):
                continue
            try:
                latest = latest_commit(repo_id)
            except Exception as e:
                log.warning("checking %s for new commits failed: %s", repo_id, e)
                continue
            known = status.get("commit") if status else indexed_commit(repo_id)
            if latest and latest != known:
                self.enqueue(repo_id)
                changed.append(repo_id)
        return changed

    def start(self) -> None:
        def work():
            while True:
                try:
                    self.run_next(block=True)
                except Exception:
                    log.exception("index job crashed")
        threading.Thread(target=work, name="index-jobs", daemon=True).start()

    def start_checking(self, repos, latest_commit, indexed_commit,
                       interval: float = CHECK_INTERVAL_SECONDS) -> None:
        def check():
            while True:
                time.sleep(interval)
                try:
                    self.queue_changed(repos(), latest_commit, indexed_commit)
                except Exception:
                    log.exception("checking for new commits crashed")
        threading.Thread(target=check, name="index-check", daemon=True).start()
