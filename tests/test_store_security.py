import hashlib
import hmac
import threading
import time

from vigil.models import JobStatus
from vigil.security import redact, verify_hmac_sha256, verify_slack_signature
from vigil.store import Store


def test_dedupe_while_active_then_new_job_after_finish():
    store = Store(":memory:")
    job, created = store.enqueue("incident", "alert:x:svc", {"n": 1})
    again, created_again = store.enqueue("incident", "alert:x:svc", {"n": 2})
    assert created and not created_again and again.id == job.id
    store.update(job.id, status=JobStatus.SUCCEEDED)
    newer, created_new = store.enqueue("incident", "alert:x:svc", {"n": 3})
    assert created_new and newer.id != job.id


def test_claim_is_atomic_across_threads():
    store = Store(":memory:")
    for i in range(50):
        store.enqueue("incident", f"k{i}", {})
    claimed: list[int] = []
    lock = threading.Lock()

    def worker():
        while (job := store.claim_next()) is not None:
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(claimed) == list(range(1, 51))  # every job exactly once


def test_resolved_alert_skips_queued_job_and_restart_requeues_running(tmp_path):
    store = Store(tmp_path / "v.db")
    a, _ = store.enqueue("incident", "a", {})
    b, _ = store.enqueue("incident", "b", {})
    assert store.skip_if_queued("a", "resolved").status == JobStatus.SKIPPED
    assert store.claim_next().id == b.id
    reopened = Store(tmp_path / "v.db")  # simulate a crash + restart
    assert reopened.requeue_stuck() == 1
    assert reopened.get(b.id).status == JobStatus.QUEUED


def test_thread_lookup_only_finds_waiting_jobs():
    store = Store(":memory:")
    job, _ = store.enqueue("task", "jira:X-1", {})
    store.add_threads(job.id, ["slack:C1:123.4", "gchat:spaces/a/threads/b"])
    assert store.find_waiting_by_thread("gchat:spaces/a/threads/b") is None
    store.update(job.id, status=JobStatus.WAITING_FOR_INPUT)
    assert store.find_waiting_by_thread("gchat:spaces/a/threads/b").id == job.id
    assert store.find_waiting_by_thread("slack:C1:123.4").id == job.id


def test_hmac_and_slack_signatures():
    body = b'{"a":1}'
    sig = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
    assert verify_hmac_sha256("s3cret", body, "sha256=" + sig, "sha256=")
    assert not verify_hmac_sha256("s3cret", body, "sha256=" + "0" * 64, "sha256=")
    ts = str(int(time.time()))
    slack_sig = "v0=" + hmac.new(b"sign", f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    assert verify_slack_signature("sign", ts, body, slack_sig)
    old = str(int(time.time()) - 3600)
    old_sig = "v0=" + hmac.new(b"sign", f"v0:{old}:".encode() + body, hashlib.sha256).hexdigest()
    assert not verify_slack_signature("sign", old, body, old_sig)  # replay protection


def test_redaction():
    text = ('token=ghp_abcdefghijklmnopqrstuvwxyz123456 key AKIAABCDEFGHIJKLMNOP '
            'url postgres://app:hunter2pass@db:5432/x Authorization: Bearer abcdefghijklmnopqrstuvwxyz')
    out = redact(text)
    for secret in ("ghp_abcdefghij", "AKIAABCDEFGHIJKLMNOP", "hunter2pass", "abcdefghijklmnopqrstuvwxyz"):
        assert secret not in out
