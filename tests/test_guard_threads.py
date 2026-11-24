"""The guard core under real parallel threads.

WebCortex runs handlers on pool threads that are real parallel threads on the free-threaded
build (3.14t): the process redactor, a policy's origin list and the strict-mode scope are read
and written from many of them at once. Writes take a lock; reads work on a snapshot; the scope
is a ContextVar, so one thread's tool call is never another's.
"""
from __future__ import annotations

import threading

from webcortex.guard import _core as core

THREADS = 16


def _run(target, n=THREADS):
    errors: list = []
    barrier = threading.Barrier(n)

    def wrapped(k):
        try:
            barrier.wait()
            target(k)
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=wrapped, args=(k,)) for k in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors[:3]


def test_redactor_adds_and_scrubs_from_many_threads():
    redactor = core.Redactor()
    values = [f"value-{i:04d}-{'q' * 12}" for i in range(4 * THREADS)]

    def work(k):
        for i in range(k, len(values), THREADS):
            redactor.add(f"S{i}", values[i])
            # Once add() returns, the value is never shown again, whatever else is being added.
            assert values[i] not in redactor.scrub(f"before {values[i]} after")
        for _ in range(100):
            redactor.scrub(" ".join(values))

    _run(work)
    out = redactor.scrub(" | ".join(values))
    assert not any(v in out for v in values)
    assert len(redactor.names()) == len(values)


def test_policy_origins_added_from_many_threads_are_all_kept():
    policy = core.Policy()

    def work(k):
        for i in range(20):
            policy.add_origin(core.Origin("https", f"api{k}-{i}.example.com"))

    _run(work)
    assert len(policy.net) == THREADS * 20


def test_a_tool_scope_is_never_visible_on_another_thread():
    policy = core.Policy(enforce="strict")
    seen: list = []
    inside = threading.Event()
    release = threading.Event()

    def in_call():
        with core.scope(policy):
            inside.set()
            release.wait(10)

    def elsewhere():
        inside.wait(10)
        seen.append(core._SCOPE.get())
        release.set()

    threads = [threading.Thread(target=in_call), threading.Thread(target=elsewhere)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert seen == [None]


def test_secrets_loaded_concurrently_are_all_registered(monkeypatch):
    for k in range(THREADS):
        monkeypatch.setenv(f"WC_HAMMER_SECRET_{k}", f"hammer-secret-value-{k:03d}")

    def work(k):
        secret = core.Secret(f"WC_HAMMER_SECRET_{k}")
        assert secret.reveal() == f"hammer-secret-value-{k:03d}"

    _run(work)
    text = " ".join(f"hammer-secret-value-{k:03d}" for k in range(THREADS))
    assert "hammer-secret-value" not in core.REDACTOR.scrub(text)
