import http.client
import threading
import urllib.error
from datetime import UTC, datetime
from typing import Any

from anki_activitywatch.aw_client import AWClient
from anki_activitywatch.core.tracker import Context, Heartbeat

BASE = "http://aw.test"
HB = Heartbeat(datetime(2026, 11, 23, 12, 0, tzinfo=UTC), Context("review", "Class::2026B::Econ::Ch03"))
BUCKET = "aw-watcher-anki-activity_MBA24.local"


class FakeAW:
    """Records calls; answers like aw-server. Set `down` to make every call fail."""

    def __init__(self, buckets: dict[str, Any] | None = None) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.buckets = dict(buckets or {})
        self.down = False

    def __call__(self, method: str, url: str, body: Any, timeout: float) -> Any:
        self.calls.append((method, url, body))
        if self.down:
            raise urllib.error.URLError("connection refused")
        if url.endswith("/api/0/info"):
            return {"hostname": "MBA24.local"}
        if url.endswith("/api/0/buckets/"):
            return self.buckets
        if method == "POST" and url.endswith(f"/buckets/{BUCKET}"):
            self.buckets[BUCKET] = body
            return None
        return None


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def make(fake: FakeAW, clock: Clock | None = None, **kw: Any) -> AWClient:
    return AWClient(BASE, 5, fetch=fake, clock=clock or Clock(), **kw)


def test_creates_bucket_then_sends_heartbeat():
    fake = FakeAW()
    assert make(fake).process(HB)
    methods = [(m, u.removeprefix(BASE)) for m, u, _ in fake.calls]
    assert methods == [
        ("GET", "/api/0/info"),
        ("GET", "/api/0/buckets/"),
        ("POST", f"/api/0/buckets/{BUCKET}"),
        ("POST", f"/api/0/buckets/{BUCKET}/heartbeat?pulsetime=10"),
    ]
    assert fake.calls[-1][2]["data"] == {"deck": "Class::2026B::Econ::Ch03", "activity": "review"}


def test_existing_bucket_is_not_recreated_and_is_checked_once():
    fake = FakeAW({BUCKET: {}})
    c = make(fake)
    c.process(HB)
    c.process(HB)
    posts = [u for m, u, _ in fake.calls if m == "POST"]
    assert posts == [f"{BASE}/api/0/buckets/{BUCKET}/heartbeat?pulsetime=10"] * 2
    assert sum(u.endswith("/info") for _, u, _ in fake.calls) == 1
    assert c.status().bucket == BUCKET
    assert c.status().last_ok == HB.timestamp


def test_failure_is_silent_and_backs_off():
    fake, clock = FakeAW(), Clock()
    fake.down = True
    c = make(fake, clock, retry_seconds=15)
    assert c.process(HB) is False
    assert "URLError" in (c.status().last_error or "")
    n = len(fake.calls)
    clock.t = 10
    assert c.process(HB) is False  # still backing off: no network call
    assert len(fake.calls) == n
    assert c.status().dropped == 1
    fake.down = False
    clock.t = 15
    assert c.process(HB) is True
    assert c.status().last_error is None


def test_bucket_is_rechecked_after_a_failure():
    fake, clock = FakeAW(), Clock()
    c = make(fake, clock)
    c.process(HB)
    fake.down = True
    c.process(HB)
    fake.down, clock.t = False, 100
    fake.calls.clear()
    c.process(HB)
    assert fake.calls[0][1].endswith("/api/0/info")


def test_bucket_conflict_304_is_fine():
    class Exists(FakeAW):
        def __call__(self, method: str, url: str, body: Any, timeout: float) -> Any:
            if method == "POST" and url.endswith(f"/buckets/{BUCKET}"):
                raise urllib.error.HTTPError(url, 304, "Not Modified", None, None)  # type: ignore[arg-type]
            return super().__call__(method, url, body, timeout)

    assert make(Exists()).process(HB)


def test_bad_response_is_caught():
    def broken(method: str, url: str, body: Any, timeout: float) -> Any:
        return {}  # no "hostname"

    c = AWClient(BASE, 5, fetch=broken, clock=Clock())
    assert c.process(HB) is False
    assert "KeyError" in (c.status().last_error or "")


def test_submit_never_blocks_and_counts_drops():
    c = make(FakeAW(), max_queue=2)
    for _ in range(5):
        c.submit(HB)  # no worker running: the queue fills
    assert c.status().dropped == 3


def test_worker_thread_sends_and_stops():
    fake = FakeAW({BUCKET: {}})
    c = make(fake)
    c.start()
    c.submit(HB)
    c.stop(wait=5)
    assert any(u.endswith("pulsetime=10") for _, u, _ in fake.calls)


def wait_for(cond: Any, timeout: float = 5.0) -> bool:
    end = threading.Event()
    for _ in range(int(timeout / 0.01)):
        if cond():
            return True
        end.wait(0.01)
    return bool(cond())


def test_incomplete_read_is_caught():
    def truncated(method: str, url: str, body: Any, timeout: float) -> Any:
        raise http.client.IncompleteRead(b"{", 10)

    c = AWClient(BASE, 5, fetch=truncated, clock=Clock())
    assert c.process(HB) is False
    assert "IncompleteRead" in (c.status().last_error or "")


def test_worker_survives_any_exception():
    """Regression: an exception outside the caught tuple used to kill the worker for the session."""
    fake = FakeAW({BUCKET: {}})
    errors = [http.client.IncompleteRead(b"", 5), RuntimeError("boom")]

    def flaky(method: str, url: str, body: Any, timeout: float) -> Any:
        if errors:
            raise errors.pop(0)
        return fake(method, url, body, timeout)

    c = AWClient(BASE, 5, fetch=flaky, clock=Clock(), retry_seconds=0)
    c.start()
    for _ in range(3):
        c.submit(HB)
    assert wait_for(lambda: c.status().last_ok is not None)
    assert c.running
    c.stop(wait=5)
    assert not errors


def test_stop_sends_what_was_queued_then_exits():
    fake = FakeAW({BUCKET: {}})
    c = make(fake)
    c.start()
    c.submit(HB)  # e.g. the end-of-event heartbeat Addon.stop sends just before stopping
    c.stop(wait=5)
    assert any(u.endswith("pulsetime=10") for _, u, _ in fake.calls)
    assert c._thread is None and not c.running


def test_stop_works_with_a_full_queue_and_keeps_a_slow_thread():
    """Regression: with the queue full the stop sentinel was dropped and the thread reference
    forgotten while the worker kept running."""
    release, entered = threading.Event(), threading.Event()
    fake = FakeAW({BUCKET: {}})

    def slow(method: str, url: str, body: Any, timeout: float) -> Any:
        entered.set()
        release.wait(5)
        return fake(method, url, body, timeout)

    c = AWClient(BASE, 5, fetch=slow, clock=Clock(), max_queue=2)
    c.start()
    c.submit(HB)
    assert entered.wait(5)  # the worker is stuck in a request
    c.submit(HB)
    c.submit(HB)  # queue full
    c.stop(wait=0.05)
    old = c._thread
    assert old is not None and old.is_alive()  # not forgotten while still running
    assert not c.running
    c.start()  # a restart gets a fresh worker and queue
    assert c._thread is not old and c.running
    release.set()
    old.join(5)
    assert not old.is_alive()  # the old worker ended once its queue was empty
    c.submit(HB)
    c.stop(wait=5)
    assert c._thread is None
