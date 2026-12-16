"""Tests for the web service — auth gate, threads, batching (4.3b), uploads,
publish parsing, and the FastAPI routes (with injected state, no Redis)."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import threading

import pytest
from fastapi.testclient import TestClient

from confighelpers import example_config, pinboard_config, plain_config
from paratrooper.agent.config import Uploads
from paratrooper.web import ThreadCoordinator, ThreadStore, is_stop_word, push
from paratrooper.web.app import AppState, create_app
from paratrooper.web.auth import verify_token
from paratrooper.web.batching import DEFAULT_WINDOW
from paratrooper.web.inbox import DiskInbox, RedisInbox, key_age_seconds, new_key
from paratrooper.web.models import ThreadEvent
from paratrooper.web.publish import (
    PublishError,
    owner_repo_from_remote,
    parse_pr_number,
)
from paratrooper.web.uploads import delete_staged, save_upload
from paratrooper.web.worker_runner import Worker


async def _noop_async(*args, **kwargs):
    """A lifespan collaborator a test does not want to run."""
    return None


# --- auth (4.2) ---------------------------------------------------------------


# The banner wording is configuration now, so a test that asks what a push says
# has to say whose words. These are the committed example's.
EXAMPLE_TEXTS = push.NotificationTexts(
    reply=example_config().notifications.reply,
    error=example_config().notifications.error,
    screenshot=example_config().pinboard.notifications.screenshot,
    pr=example_config().pinboard.notifications.pr,
)


def test_verify_token(monkeypatch):
    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "s3cret")
    assert verify_token("s3cret")
    assert not verify_token("wrong")
    assert not verify_token(None)
    assert not verify_token("")


# --- db (4.3) -----------------------------------------------------------------

def test_thread_store_roundtrip(tmp_path):
    store = ThreadStore(tmp_path / "t.sqlite")

    def msg(thread, role, payload, kind=None):
        return ThreadEvent(
            thread_id=thread, role=role, payload=payload, ts="2026-06-30T00:00:00Z", kind=kind
        )

    s1 = store.add_message(msg("d", "user", "hi"))
    store.add_message(msg("d", "agent", "hello", kind="done"))
    store.add_message(msg("other", "user", "x"))
    # catch-up since seq
    rows = store.messages("d", since_seq=s1)
    assert [m.payload for _, m in rows] == ["hello"]
    # full thread
    assert len(store.messages("d")) == 2
    # recent for job context
    assert [m.payload for m in store.recent("d", n=10)] == ["hi", "hello"]


# --- batching (4.3b) ----------------------------------------------------------

def test_is_stop_word():
    assert is_stop_word("STOP")
    assert is_stop_word("cancel")
    assert is_stop_word("Stop now please")  # leading token
    assert not is_stop_word("please stop")
    assert not is_stop_word("add a photo")
    assert not is_stop_word("")


def _run(coro):
    return asyncio.run(coro)


def _recorders():
    """Async enqueue/interrupt callbacks that record their calls (the coordinator
    awaits them, so they must be coroutines)."""
    enqueued: list = []
    interrupted: list = []

    async def enqueue(t, j, text, atts):
        enqueued.append({"thread": t, "job": j, "text": text, "atts": atts})

    async def interrupt(t, j):
        interrupted.append(j)

    return enqueue, interrupt, enqueued, interrupted


def test_batching_coalesces_into_one_job():
    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.05)
        await coord.handle_message("d", "add this", ["k1"])
        await coord.handle_message("d", "make it big", ["k2"])  # resets window
        await asyncio.sleep(0.12)
        assert len(enqueued) == 1  # one bundled job
        assert enqueued[0]["text"] == "add this\nmake it big"
        assert enqueued[0]["atts"] == ["k1", "k2"]

    _run(scenario())


def test_batching_stop_discards_pending():
    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.05)
        await coord.handle_message("d", "add this", [])
        status = await coord.handle_message("d", "STOP", [])
        assert status == "discarded"
        await asyncio.sleep(0.12)
        assert enqueued == []  # the pending batch never fired

    _run(scenario())


def test_batching_stop_interrupts_running_job():
    async def scenario():
        enq, intr, enqueued, interrupted = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        await coord.handle_message("d", "add this", [])
        await asyncio.sleep(0.06)  # job fires -> running
        assert len(enqueued) == 1
        status = await coord.handle_message("d", "CANCEL", [])
        assert status == "interrupted"
        assert interrupted == [enqueued[0]["job"]]  # interrupted the running job id

    _run(scenario())


def test_midrun_send_cancels_run_and_reruns_once():
    """A send while a run is in flight supersedes it: the run is interrupted
    (same machinery as STOP), its batch folds back in front of the new message,
    and after the quiet window ONE fresh job covers everything."""
    async def scenario():
        enq, intr, enqueued, interrupted = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        await coord.handle_message("d", "first", ["k1"])
        await asyncio.sleep(0.05)  # fires -> running
        status = await coord.handle_message("d", "actually blue", ["k2"])
        assert status == "superseded"
        assert interrupted == [enqueued[0]["job"]]  # cancelled the running job
        assert coord.was_superseded("d", enqueued[0]["job"])
        await coord.job_finished("d")  # the cancelled run lands its terminal
        assert not coord.was_superseded("d", enqueued[0]["job"])  # bookkeeping done
        await asyncio.sleep(0.05)
        assert [e["text"] for e in enqueued] == ["first", "first\nactually blue"]
        assert enqueued[1]["atts"] == ["k1", "k2"]  # attachments fold back too
        assert enqueued[1]["job"] != enqueued[0]["job"]  # a genuinely fresh run

    _run(scenario())


def test_burst_folds_into_one_rerun():
    """Three texts in a burst -> one interrupt, one rerun, every message in it."""
    async def scenario():
        enq, intr, enqueued, interrupted = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        await coord.handle_message("d", "first", [])
        await asyncio.sleep(0.05)  # running
        await coord.handle_message("d", "two", [])  # supersedes the run
        await coord.handle_message("d", "three", [])  # cancel already sent: buffers
        assert interrupted == [enqueued[0]["job"]]  # ONE interrupt, not one per text
        await coord.job_finished("d")
        await coord.handle_message("d", "four", [])  # lands inside the window
        await asyncio.sleep(0.05)
        assert len(enqueued) == 2  # exactly one rerun for the whole burst
        assert enqueued[1]["text"] == "first\ntwo\nthree\nfour"

    _run(scenario())


def test_rerun_window_resets_on_each_send():
    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.06)
        await coord.handle_message("d", "first", [])
        await asyncio.sleep(0.1)  # fires -> running
        await coord.handle_message("d", "two", [])  # supersede; window armed
        await coord.job_finished("d")  # cancel confirmed quickly
        await asyncio.sleep(0.04)
        await coord.handle_message("d", "three", [])  # resets the window
        await asyncio.sleep(0.04)  # past the FIRST window's expiry, not the reset one
        assert len(enqueued) == 1  # not fired: the window counts from the last send
        await asyncio.sleep(0.05)  # now past quiet since "three"
        assert len(enqueued) == 2
        assert enqueued[1]["text"] == "first\ntwo\nthree"

    _run(scenario())


def test_stop_mid_window_cancels_without_rerun():
    """STOP arriving while a rerun waits out its quiet window kills the rerun —
    whether the superseded run is still dying or already reported terminal."""
    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        # STOP while the superseded run is still dying
        await coord.handle_message("d", "first", [])
        await asyncio.sleep(0.05)  # running
        await coord.handle_message("d", "wait", [])  # supersede; window armed
        status = await coord.handle_message("d", "STOP", [])
        assert status == "interrupted"
        await coord.job_finished("d")  # the cancelled run lands its terminal
        await asyncio.sleep(0.06)
        assert len(enqueued) == 1  # no rerun ever fires
        assert not coord.has_pending()
        # STOP after the terminal already landed (pure window pending)
        await coord.handle_message("e", "first", [])
        await asyncio.sleep(0.05)
        await coord.handle_message("e", "wait", [])
        await coord.job_finished("e")
        status = await coord.handle_message("e", "CANCEL", [])
        assert status == "discarded"
        await asyncio.sleep(0.06)
        assert [x["thread"] for x in enqueued] == ["d", "e"]  # no rerun on either

    _run(scenario())


def test_default_window_is_seven_seconds():
    # Akash's number — and ONE number: the pre-run batch window and the rerun
    # quiet window are the same timer over the same buffer
    assert DEFAULT_WINDOW == 7.0


def _relay_state(tmp_path, coord):
    """AppState trimmed to what _relay_result touches (no render -> the
    suspend machinery short-circuits before ever reaching the queue)."""
    return AppState(config=example_config(), store=ThreadStore(tmp_path / "t.sqlite"),
                    queue=object(), coordinator=coord, inbox=DiskInbox(tmp_path / "ib"))


def test_relay_discards_everything_from_a_superseded_run(tmp_path, monkeypatch):
    """The history invariant behind send-while-running: the run is cancelled
    BEFORE anything is saved, so no event it still emits — interim or terminal
    — may reach the store; the terminal only does its bookkeeping, releasing
    the rerun, whose own results then persist exactly as always."""
    from paratrooper.web.app import _relay_result
    from paratrooper.web.models import ResultMessage

    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)

    async def scenario():
        enq, intr, enqueued, interrupted = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        state = _relay_state(tmp_path, coord)
        await coord.handle_message("d", "first", [])
        await asyncio.sleep(0.05)  # fires -> running
        job1 = enqueued[0]["job"]
        await coord.handle_message("d", "wait, also this", [])  # supersedes job1
        assert interrupted == [job1]
        for r in [ResultMessage(job_id=job1, kind="update", payload="halfway"),
                  ResultMessage(job_id=job1, kind="error", payload="interrupted")]:
            await _relay_result(state, "d", r)
        assert state.store.messages("d") == []  # nothing of the dead run saved
        await asyncio.sleep(0.05)  # the terminal released the rerun's window
        assert [e["text"] for e in enqueued] == ["first", "first\nwait, also this"]
        done = ResultMessage(job_id=enqueued[1]["job"], kind="done", payload="fresh reply")
        await _relay_result(state, "d", done)
        [(_seq, ev)] = state.store.messages("d")
        assert ev.kind == "done" and ev.payload == "fresh reply"  # today-path intact

    _run(scenario())


def test_relay_discards_a_done_that_lost_the_race(tmp_path, monkeypatch):
    """cancel-before-finish, the razor's edge: the run finished and its 'done'
    was already in flight when the new text superseded it. The cancel decision
    preceded persistence, so that reply must still be discarded — the burst
    ends with the ONE rerun reply, never two."""
    from paratrooper.web.app import _relay_result
    from paratrooper.web.models import ResultMessage

    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)

    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        state = _relay_state(tmp_path, coord)
        await coord.handle_message("d", "first", [])
        await asyncio.sleep(0.05)  # running
        await coord.handle_message("d", "one more thing", [])  # supersede
        stale = ResultMessage(job_id=enqueued[0]["job"], kind="done", payload="stale reply")
        await _relay_result(state, "d", stale)  # the racing terminal
        assert state.store.messages("d") == []  # never saved
        await asyncio.sleep(0.05)
        assert len(enqueued) == 2  # its terminal still released the rerun

    _run(scenario())


def test_concurrent_terminal_pushes_keep_each_thread_and_job_payload_isolated(
    tmp_path, monkeypatch
):
    """Overlapping relay tasks must build each push from their own result,
    never from a process-global or store-level "latest reply" lookup."""
    from paratrooper.web import push
    from paratrooper.web.app import _relay_result, _settle_push_tasks
    from paratrooper.web.models import ResultMessage

    class Coordinator:
        def __init__(self):
            self.finished = []

        def was_superseded(self, _thread_id, _job_id):
            return False

        async def job_finished(self, thread_id):
            self.finished.append(thread_id)

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    sent = []

    def record_send(_subscription, payload, _cfg):
        sent.append(payload)
        return True

    monkeypatch.setattr(push, "send_push", record_send)

    async def scenario():
        coord = Coordinator()
        state = _relay_state(tmp_path, coord)
        state.store.add_subscription("https://push.example/device", '{"endpoint":"x"}')
        alpha = "alpha reply " + "a" * 230
        beta = "beta failure for this job"
        await asyncio.gather(
            _relay_result(
                state, "thread-alpha",
                ResultMessage(job_id="job-alpha", kind="done", payload=alpha),
            ),
            _relay_result(
                state, "thread-beta",
                ResultMessage(job_id="job-beta", kind="error", payload=beta),
            ),
        )
        await _settle_push_tasks(state)

        assert sorted(sent) == sorted([
            push.notification_text("done", EXAMPLE_TEXTS, alpha),
            push.notification_text("error", EXAMPLE_TEXTS, beta),
        ])
        [(_, alpha_event)] = state.store.messages("thread-alpha")
        [(_, beta_event)] = state.store.messages("thread-beta")
        assert alpha_event.payload == alpha and alpha_event.kind == "done"
        assert beta_event.payload == beta and beta_event.kind == "error"
        assert sorted(coord.finished) == ["thread-alpha", "thread-beta"]

    _run(scenario())


def test_terminal_bookkeeping_and_linger_start_before_push_finishes(tmp_path, monkeypatch):
    """A slow notification provider must not hold worker shutdown bookkeeping hostage."""
    from paratrooper.web import push
    from paratrooper.web.app import _cancel_linger, _relay_result, _settle_push_tasks
    from paratrooper.web.models import ResultMessage

    class Coordinator:
        finished = False

        def was_superseded(self, _thread_id, _job_id):
            return False

        async def job_finished(self, _thread_id):
            self.finished = True

        def has_pending(self):
            return not self.finished

    class Queue:
        async def pending_jobs(self):
            return 0

    class Render:
        async def suspend_worker(self):
            return True

    push_started = threading.Event()
    release_push = threading.Event()

    def blocked_send(_subscription, _payload, _cfg):
        push_started.set()
        assert release_push.wait(timeout=1)
        return True

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    monkeypatch.setattr(push, "send_push", blocked_send)

    async def scenario():
        coord = Coordinator()
        state = AppState(
            config=example_config(),
            store=ThreadStore(tmp_path / "order.sqlite"),
            queue=Queue(),
            coordinator=coord,
            inbox=DiskInbox(tmp_path / "ib-order"),
            render=Render(),
            linger_s=60,
        )
        state.store.add_subscription("https://push.example/device", '{"endpoint":"x"}')
        relay = asyncio.create_task(_relay_result(
            state,
            "default",
            ResultMessage(job_id="job", kind="done", payload="finished"),
        ))
        try:
            for _ in range(100):
                if push_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert push_started.is_set()
            assert coord.finished
            assert state.linger_task is not None and not state.linger_task.done()
        finally:
            release_push.set()
            await relay
            await _settle_push_tasks(state)
            _cancel_linger(state)
            await asyncio.sleep(0)

    _run(scenario())


def test_slow_push_does_not_block_the_next_threads_terminal(tmp_path, monkeypatch):
    """One provider stall must not hold the sole Redis result relay."""
    from paratrooper.web import push
    from paratrooper.web.app import _relay_result, _settle_push_tasks
    from paratrooper.web.models import ResultMessage

    class Coordinator:
        def __init__(self):
            self.finished = []

        def was_superseded(self, _thread_id, _job_id):
            return False

        async def job_finished(self, thread_id):
            self.finished.append(thread_id)

    push_started = threading.Event()
    release_push = threading.Event()

    def send(_subscription, payload, _cfg):
        if payload == "slow reply":
            push_started.set()
            assert release_push.wait(timeout=1)
        return True

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    monkeypatch.setattr(push, "send_push", send)

    async def scenario():
        coord = Coordinator()
        state = _relay_state(tmp_path, coord)
        state.store.add_subscription("https://push.example/device", '{"endpoint":"x"}')
        first = asyncio.create_task(_relay_result(
            state,
            "alpha",
            ResultMessage(job_id="job-alpha", kind="done", payload="slow reply"),
        ))
        try:
            for _ in range(100):
                if push_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert push_started.is_set()
            assert first.done()
            await first
            await _relay_result(
                state,
                "beta",
                ResultMessage(job_id="job-beta", kind="done", payload="fast reply"),
            )
            assert coord.finished == ["alpha", "beta"]
        finally:
            release_push.set()
            await _settle_push_tasks(state)

    _run(scenario())


def test_push_fanout_starts_subscriptions_in_parallel(tmp_path, monkeypatch):
    from paratrooper.web import push
    from paratrooper.web.app import _maybe_push

    started = []
    lock = threading.Lock()
    all_started = threading.Event()
    release = threading.Event()

    def send(subscription, _payload, _cfg):
        with lock:
            started.append(subscription["endpoint"])
            if len(started) == 2:
                all_started.set()
        assert release.wait(timeout=1)
        return True

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    monkeypatch.setattr(push, "send_push", send)

    async def scenario():
        state = _relay_state(tmp_path, object())
        state.store.add_subscription("one", '{"endpoint":"one"}')
        state.store.add_subscription("two", '{"endpoint":"two"}')
        task = asyncio.create_task(_maybe_push(state, "d", "done", "reply"))
        try:
            for _ in range(100):
                if all_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert all_started.is_set()
            assert sorted(started) == ["one", "two"]
        finally:
            release.set()
            await task

    _run(scenario())


def test_redis_idle_check_failure_does_not_skip_push(tmp_path, monkeypatch):
    from redis import exceptions as redis_exc

    from paratrooper.web import push
    from paratrooper.web.app import _relay_result, _settle_push_tasks
    from paratrooper.web.models import ResultMessage

    class Coordinator:
        def was_superseded(self, _thread_id, _job_id):
            return False

        async def job_finished(self, _thread_id):
            pass

        def has_pending(self):
            return False

    class BrokenQueue:
        async def pending_jobs(self):
            raise redis_exc.ConnectionError("redis unavailable")

    class Render:
        async def suspend_worker(self):
            return True

    sent = []
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    monkeypatch.setattr(
        push,
        "send_push",
        lambda _subscription, payload, _cfg: sent.append(payload) or True,
    )

    async def scenario():
        state = AppState(
            config=example_config(),
            store=ThreadStore(tmp_path / "redis-push.sqlite"),
            queue=BrokenQueue(),
            coordinator=Coordinator(),
            inbox=DiskInbox(tmp_path / "ib-redis-push"),
            render=Render(),
        )
        state.store.add_subscription("https://push.example/device", '{"endpoint":"x"}')
        with pytest.raises(redis_exc.ConnectionError):
            await _relay_result(
                state,
                "default",
                ResultMessage(job_id="job", kind="done", payload="still notify"),
            )
        await _settle_push_tasks(state)
        assert sent == ["still notify"]

    _run(scenario())


def test_cancelling_push_cannot_touch_store_after_close(tmp_path, monkeypatch):
    from paratrooper.web import push
    from paratrooper.web.app import _schedule_push, _settle_push_tasks

    push_started = threading.Event()
    release_push = threading.Event()
    push_finished = threading.Event()
    post_close_removals = []

    def expired(_subscription, _payload, _cfg):
        push_started.set()
        assert release_push.wait(timeout=1)
        push_finished.set()
        return False

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    monkeypatch.setattr(push, "send_push", expired)

    async def scenario():
        state = _relay_state(tmp_path, object())
        state.store.add_subscription("https://push.example/device", '{"endpoint":"x"}')
        closed = False
        original_remove = state.store.remove_subscription

        def track_remove(endpoint):
            if closed:
                post_close_removals.append(endpoint)
            else:
                original_remove(endpoint)

        monkeypatch.setattr(state.store, "remove_subscription", track_remove)
        _schedule_push(state, "d", "done", "reply")
        for _ in range(100):
            if push_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert push_started.is_set()
        await _settle_push_tasks(state, cancel=True)
        assert state.push_tasks == set()
        closed = True
        state.store.close()
        release_push.set()
        assert await asyncio.to_thread(push_finished.wait, 1)
        await asyncio.sleep(0.05)
        assert post_close_removals == []

    _run(scenario())


# --- push presence: the app on screen is the reason NOT to push ---------------
#
# The push used to leave the instant a result arrived, and nothing in the server
# knew where the reader was. So a banner and a badge could announce a reply the
# app was deliberately HOLDING under his thumbs (pwa/src/hold.ts), or one his
# next message had already taken back (the retract path in /api/send) — and a
# push Apple delivered late landed after he had left the app, where the service
# worker's "is a window visible right now" rule no longer suppresses anything.
# The decision moved here, onto what the app itself says over its open socket.

class _PresenceSocket:
    """A socket stand-in. Hashable, because the presence map is keyed by the
    object itself, and able to take a broadcast, because the relay fans the
    event out before it notifies — a socket that raises there is discarded."""

    def __init__(self):
        self.sent = []

    async def send_json(self, data):
        self.sent.append(data)


def _presence_probe(tmp_path, monkeypatch):
    """A relay state with one registered device, and the list every push that
    actually goes out lands in."""
    from paratrooper.web import push

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    sent: list = []
    monkeypatch.setattr(
        push, "send_push", lambda _sub, payload, _cfg: sent.append(payload) or True
    )
    state = _relay_state(tmp_path, object())
    state.store.add_subscription("https://push.example/device", '{"endpoint":"x"}')
    return state, sent


def _socket_on_screen(state, thread_id, age_s=0.0):
    """A connected socket whose last "on screen now" is ``age_s`` seconds old."""
    import time

    from paratrooper.web.app import Presence

    ws = _PresenceSocket()
    state.sockets.setdefault(thread_id, set()).add(ws)
    state.presence[ws] = Presence(seen=time.monotonic() - age_s)
    return ws


def _eventually(predicate, timeout=2.0):
    """Wait for the socket loop to catch up. TestClient runs the app on its own
    portal thread, so a frame that has been SENT has not necessarily been read."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_push_is_skipped_while_the_app_is_on_screen(tmp_path, monkeypatch, caplog):
    """The banner this whole path exists to stop: a reply finishing while he is
    reading the thread. The app said so over the socket a moment ago, so nothing
    is sent at all — and the log says which thread and how fresh the reading was,
    since a suppressed push and a push that never had anywhere to go otherwise
    read exactly alike."""
    import logging

    from paratrooper.web.app import _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    _socket_on_screen(state, "d", age_s=1.0)
    with caplog.at_level(logging.INFO, logger="paratrooper.web.app"):
        _run(_maybe_push(state, "d", "done", "reply"))
    assert sent == []
    [line] = [r.message for r in caplog.records if "web push skipped" in r.message]
    assert "app on screen" in line and "thread=d" in line and "fresh=" in line


def test_a_stale_on_screen_reading_still_pushes(tmp_path, monkeypatch):
    """Silence is not presence. iOS freezes a backgrounded page before it can
    say anything and tears its socket down with no close event, so past the
    freshness window the last ping means nothing and the notification goes."""
    from paratrooper.web.app import PRESENCE_FRESH_S, _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    _socket_on_screen(state, "d", age_s=PRESENCE_FRESH_S + 1)
    _run(_maybe_push(state, "d", "done", "reply"))
    assert sent == ["reply"]


def test_an_away_frame_pushes_without_waiting_the_window_out(tmp_path, monkeypatch):
    """He left one second after the last ping. The away frame is the whole
    reason the window does not have to run out first — this is the ordinary
    case, and waiting a minute for it would be a minute of missed replies."""
    from paratrooper.web.app import _maybe_push, _note_presence

    state, sent = _presence_probe(tmp_path, monkeypatch)
    ws = _socket_on_screen(state, "d", age_s=1.0)
    _note_presence(state, "d", ws, on_screen=False)
    _run(_maybe_push(state, "d", "done", "reply"))
    assert sent == ["reply"]
    # and coming back clears it again, on the SAME socket
    _note_presence(state, "d", ws, on_screen=True)
    _run(_maybe_push(state, "d", "done", "second reply"))
    assert sent == ["reply"]


def test_a_socket_that_never_pinged_does_not_suppress(tmp_path, monkeypatch):
    """A connection is not a reader. The two mistakes are not symmetric: an
    unnecessary push is caught a second time by the service worker's own
    visibility check, and a withheld one is simply lost."""
    from paratrooper.web.app import _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    state.sockets["d"] = {_PresenceSocket()}  # connected, has said nothing
    _run(_maybe_push(state, "d", "done", "reply"))
    assert sent == ["reply"]


def test_a_reader_on_another_thread_does_not_hold_this_ones_push(tmp_path, monkeypatch):
    """Scoped by thread, like state.sockets. Sitting in one conversation cannot
    silence the notification for another."""
    from paratrooper.web.app import _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    _socket_on_screen(state, "other", age_s=0.0)
    _run(_maybe_push(state, "d", "done", "reply"))
    assert sent == ["reply"]
    _run(_maybe_push(state, "other", "done", "second reply"))  # its own thread: held
    assert sent == ["reply"]


def _notify_frames(ws):
    return [f for f in ws.sent if f.get("kind") == "notify"]


def test_a_notifying_result_tells_the_screens_what_the_banner_says(tmp_path, monkeypatch):
    """The Mac app has no web push, so a result that would notify also reaches
    its socket as a one-off frame carrying the phone banner's own words."""
    from paratrooper.web.app import _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    ws = _PresenceSocket()  # connected, has never said it is looking
    state.sockets["d"] = {ws}
    _run(_maybe_push(state, "d", "done", "reply"))
    assert ws.sent == [{"thread_id": "d", "kind": "notify", "text": "reply"}]
    assert sent == ["reply"]


def test_the_banner_frame_needs_no_push_keys(tmp_path, monkeypatch):
    """A deployment without web push still gets Mac banners."""
    from paratrooper.web.app import _maybe_push

    for name in ("VAPID_PRIVATE_KEY", "VAPID_SUBJECT", "VAPID_PUBLIC_KEY"):
        monkeypatch.delenv(name, raising=False)
    state = _relay_state(tmp_path, object())
    ws = _PresenceSocket()
    state.sockets["d"] = {ws}
    _run(_maybe_push(state, "d", "done", "reply"))
    assert ws.sent == [{"thread_id": "d", "kind": "notify", "text": "reply"}]


def test_no_banner_frame_while_someone_is_looking(tmp_path, monkeypatch):
    """The same reading that holds the phone's push back holds the Mac's banner."""
    from paratrooper.web.app import _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    looking = _socket_on_screen(state, "d", age_s=1.0)
    other = _PresenceSocket()
    state.sockets["d"].add(other)
    _run(_maybe_push(state, "d", "done", "reply"))
    assert _notify_frames(looking) == [] and _notify_frames(other) == []
    assert sent == []


def test_a_kind_that_never_notifies_sends_no_banner_frame(tmp_path, monkeypatch):
    """A working frame is not a result: nothing is sent to anyone."""
    from paratrooper.web.app import _maybe_push

    state, sent = _presence_probe(tmp_path, monkeypatch)
    ws = _PresenceSocket()
    state.sockets["d"] = {ws}
    _run(_maybe_push(state, "d", "working", "busy"))
    assert ws.sent == [] and sent == []


def test_the_relay_hands_the_push_the_results_own_thread(tmp_path, monkeypatch):
    """The end-to-end shape: the relay knows the thread from the pubsub channel
    it read the result off, and that thread is what the decision is made against
    — not "some socket somewhere is open"."""
    from paratrooper.web.app import _relay_result, _settle_push_tasks
    from paratrooper.web.models import ResultMessage

    class Coordinator:
        def was_superseded(self, _thread_id, _job_id):
            return False

        async def job_finished(self, _thread_id):
            pass

    state, sent = _presence_probe(tmp_path, monkeypatch)
    state.coordinator = Coordinator()
    reading = _socket_on_screen(state, "d", age_s=1.0)

    async def scenario():
        await _relay_result(state, "d", ResultMessage(job_id="j1", kind="done", payload="held"))
        await _relay_result(
            state, "elsewhere", ResultMessage(job_id="j2", kind="done", payload="sent")
        )
        await _settle_push_tasks(state)

    _run(scenario())
    assert sent == ["sent"]  # the thread he is reading is the only one held back
    # the reply itself still reached the socket both times: this is the banner,
    # not the message
    assert [f["payload"] for f in reading.sent] == ["held"]


def test_the_freshness_window_is_two_client_keepalives_plus_margin():
    """PRESENCE_FRESH_S is derived from an interval the server cannot read, so
    the derivation is pinned across the two files instead. Two intervals, so one
    dropped ping on a bad link does not start pushing to a reader looking
    straight at the reply — and not much more, so a phone whose away frame never
    left it cannot swallow a real notification for long."""
    import re
    from pathlib import Path

    from paratrooper.web.app import PRESENCE_FRESH_S

    resume = (Path(__file__).resolve().parents[1] / "pwa" / "src" / "resume.ts").read_text()
    match = re.search(r"export const KEEPALIVE_MS = (\d+);", resume)
    assert match, "the client's keep-alive interval is what this window is built from"
    keepalive_s = int(match.group(1)) / 1000
    assert 2 * keepalive_s <= PRESENCE_FRESH_S <= 3 * keepalive_s


def test_ws_reads_the_two_presence_frames_and_ignores_everything_else(client, caplog):
    """The socket loop used to throw every frame away. It now reads exactly two
    bytes' worth of meaning off it, in order, and anything else is the no-op it
    always was — the loop must not be something a stray frame can kill."""
    import logging

    from paratrooper.web.app import PRESENCE_AWAY, PRESENCE_PING

    state = client.app.state.app_state
    with caplog.at_level(logging.INFO, logger="paratrooper.holddiag"):
        with client.websocket_connect("/ws?token=tok&thread=d&since=0") as sock:
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: len(state.presence) == 1)
            [record] = list(state.presence.values())
            assert record.away is False
            pinged_at = record.seen

            sock.send_text("sends still go via POST")  # ignored, exactly as before
            sock.send_text(PRESENCE_AWAY)
            assert _eventually(lambda: record.away)
            # frames are read in order, so the away landing proves the stray one
            # was read too — and it moved nothing
            assert record.seen == pinged_at
            assert len(state.presence) == 1

            sock.send_text(PRESENCE_PING)  # back on screen clears the flag
            assert _eventually(lambda: not record.away)
            assert record.seen > pinged_at

        # the record dies with the socket: a phone iOS took the connection away
        # from has said nothing, which is not the same as being here
        assert _eventually(lambda: not state.presence)

    trail = [r.message for r in caplog.records if "holddiag presence" in r.message]
    assert trail == [
        "holddiag presence thread=d state=on-screen",
        "holddiag presence thread=d state=away",
        "holddiag presence thread=d state=on-screen",
        "holddiag presence thread=d state=closed",
    ]


# --- uploads (4.3) ------------------------------------------------------------

def test_save_upload_key_and_traversal(tmp_path):
    key, size = save_upload(tmp_path, "../../etc/passwd", b"data")
    assert "/" not in key and size == 4  # opaque key, no path component
    assert (tmp_path / key).read_bytes() == b"data"
    key2, _ = save_upload(tmp_path, "photo.JPG", b"img")
    assert key2.endswith(".jpg")
    delete_staged(tmp_path, key)
    assert not (tmp_path / key).exists()
    delete_staged(tmp_path, key)  # idempotent (missing_ok)


def test_new_key_extension():
    assert new_key("photo.JPEG").endswith(".jpeg")
    assert new_key("../evil").count("/") == 0


# --- keys that become paths ----------------------------------------------------

# Every one of these is a value that could arrive as an attachment key: the list
# on a send is client-supplied, and it rides a persisted row and the queue
# before the worker joins it onto its own inbox folder.
TRAVERSALS = [
    "../../etc/passwd",
    "..",
    ".",
    "../secret.png",
    "sub/dir.png",
    "sub\\dir.png",
    "/etc/passwd",
    ".hidden.png",
    "with space.png",
    "key\x00.png",
    "key\n.png",
    "",
    "a" * 200,
    None,
    42,
]


def test_safe_segment_refuses_everything_that_is_not_one_segment():
    from paratrooper.web.uploads import UnsafeKey, safe_segment

    for value in TRAVERSALS:
        with pytest.raises(UnsafeKey):
            safe_segment(value)
    # and the keys the app actually mints go straight through, unchanged
    for good in (new_key("photo.jpeg"), new_key(None), "abc123.png", "a"):
        assert safe_segment(good) == good


def test_the_inbox_refuses_a_key_that_would_leave_its_folder(tmp_path):
    from paratrooper.web.uploads import UnsafeKey

    inbox = DiskInbox(tmp_path / "inbox")
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not yours")

    async def scenario():
        for value in TRAVERSALS + ["../outside.png"]:
            with pytest.raises(UnsafeKey):
                await inbox.put(value, b"written")
            with pytest.raises(UnsafeKey):
                await inbox.get(value)
            with pytest.raises(UnsafeKey):
                await inbox.delete(value)
        # nothing was written, nothing was read, nothing was removed
        assert outside.read_bytes() == b"not yours"
        # and a real key still round-trips
        key = new_key("photo.png")
        await inbox.put(key, b"pixels")
        assert await inbox.get(key) == b"pixels"
        await inbox.delete(key)

    _run(scenario())


def test_delete_staged_refuses_a_traversal_instead_of_trimming_it(tmp_path):
    from paratrooper.web.uploads import UnsafeKey

    (tmp_path / "outside.png").write_bytes(b"not yours")
    staged = tmp_path / "inbox"
    staged.mkdir()
    for value in TRAVERSALS + ["../outside.png"]:
        with pytest.raises(UnsafeKey):
            delete_staged(staged, value)
    assert (tmp_path / "outside.png").exists()
    # ``Path(key).name`` used to turn ".." into "" and land the unlink on the
    # inbox folder itself; the folder is still here because nothing was trimmed
    assert staged.is_dir()


def _aged_key(seconds_old: int, filename: str = "photo.jpeg") -> str:
    """An inbox key that looks minted ``seconds_old`` ago. Built by rewinding a
    real key's own stamp, so it can't drift from whatever new_key mints."""
    stamp, _, rest = new_key(filename).partition("-")
    return f"{int(stamp) - seconds_old}-{rest}"


def test_key_carries_its_upload_time():
    """The key is the only thing a reader still holds once the blob is gone, so
    the age has to travel in it."""
    assert key_age_seconds(new_key("photo.jpeg")) < 5
    assert key_age_seconds(_aged_key(30 * 3600)) > 24 * 3600
    # keys minted before the stamp existed, and anything hand-made: unknown age,
    # never a guess in either direction
    assert key_age_seconds("deadbeef" * 4 + ".jpeg") is None
    assert key_age_seconds("not-a-stamp.jpeg") is None


def test_disk_inbox_roundtrip(tmp_path):
    async def scenario():
        ib = DiskInbox(tmp_path / "ib")
        await ib.put("k.png", b"\x00\xff binary")
        assert await ib.get("k.png") == b"\x00\xff binary"
        await ib.delete("k.png")

    _run(scenario())


class _FakeRedis:
    def __init__(self):
        self.store: dict = {}

    async def set(self, k, v, ex=None):
        self.store[k] = v

    async def get(self, k):
        return self.store.get(k)

    async def delete(self, k):
        self.store.pop(k, None)


def test_redis_inbox_preserves_binary_through_base64():
    async def scenario():
        ib = RedisInbox(_FakeRedis(), ttl=24 * 3600)
        blob = bytes(range(256))  # all byte values, incl. non-utf8
        await ib.put("k.webp", blob)
        assert await ib.get("k.webp") == blob  # survives decode_responses=True
        await ib.delete("k.webp")
        with pytest.raises(KeyError):
            await ib.get("k.webp")

    _run(scenario())


# --- publish (4.4) ------------------------------------------------------------

def test_parse_pr_number():
    assert parse_pr_number("https://github.com/o/r/pull/42") == 42
    assert parse_pr_number("12") == 12
    assert parse_pr_number("#7") == 7
    with pytest.raises(PublishError):
        parse_pr_number("not-a-pr")


def test_owner_repo_from_remote():
    https = "https://github.com/AsteroidHunter/webpage.git"
    assert owner_repo_from_remote(https) == ("AsteroidHunter", "webpage")
    assert owner_repo_from_remote("git@github.com:o/r") == ("o", "r")


# --- publish: what a tap is allowed to merge ----------------------------------
#
# The owner and repository come from configuration and only the number comes off
# the phone, so every one of these drives the real GitHub calls through a mock
# transport: the refusal has to be produced by what the API actually answered,
# not by a stubbed-out helper.

def _pr(ref="paratrooper/desert-new-photo", full_name="o/r", sha="head1"):
    return {"number": 5, "head": {"ref": ref, "sha": sha, "repo": {"full_name": full_name}}}


def _github(handler):
    """An httpx client whose requests never leave the process."""
    import httpx as _httpx

    return _httpx.Client(transport=_httpx.MockTransport(handler))


def _pr_transport(pr, *, merge_status=200, merge_body=None):
    """Answer the PR read with ``pr`` and the merge with ``merge_status``,
    recording what the merge was actually asked to do."""
    import json as _json

    import httpx as _httpx

    seen: dict = {}

    def handler(request: _httpx.Request) -> _httpx.Response:
        if request.method == "GET":
            return _httpx.Response(200, json=pr)
        seen["url"] = str(request.url)
        seen["body"] = _json.loads(request.content)
        body = merge_body if merge_body is not None else {"sha": "merged1", "merged": True}
        return _httpx.Response(merge_status, json=body)

    return handler, seen


def test_publish_refuses_a_pull_request_that_is_not_the_agents_branch():
    from paratrooper.web import publish as pub

    handler, _ = _pr_transport(_pr(ref="main"))
    with _github(handler) as http:
        got = pub.get_pull_request("o", "r", 5, token="t", client=http)
    with pytest.raises(PublishError, match="not one of Paratrooper's own branches"):
        pub.check_publishable(got, owner="o", repo="r", branch_prefix="paratrooper")

    # and a branch that merely starts with the letters is not the namespace
    handler, _ = _pr_transport(_pr(ref="paratrooperX/sneaky"))
    with _github(handler) as http:
        got = pub.get_pull_request("o", "r", 5, token="t", client=http)
    with pytest.raises(PublishError, match="not one of Paratrooper's own branches"):
        pub.check_publishable(got, owner="o", repo="r", branch_prefix="paratrooper")


def test_publish_refuses_a_pull_request_from_another_repository():
    from paratrooper.web import publish as pub

    handler, _ = _pr_transport(_pr(full_name="someone-else/fork"))
    with _github(handler) as http:
        got = pub.get_pull_request("o", "r", 5, token="t", client=http)
    with pytest.raises(PublishError, match="different repository"):
        pub.check_publishable(got, owner="o", repo="r", branch_prefix="paratrooper")


def test_publish_pins_the_head_commit_into_the_merge():
    """The screenshot the owner approved was of ONE commit, so that commit is
    what the merge asks for."""
    from paratrooper.web import publish as pub

    handler, seen = _pr_transport(_pr(sha="c0ffee"))
    with _github(handler) as http:
        got = pub.get_pull_request("o", "r", 5, token="t", client=http)
        head = pub.check_publishable(got, owner="o", repo="r", branch_prefix="paratrooper")
        result = pub.merge_pull_request("o", "r", 5, token="t", sha=head, client=http)
    assert head == "c0ffee"
    assert seen["body"] == {"merge_method": "squash", "sha": "c0ffee"}
    assert result["merged"] is True


def test_publish_refuses_a_branch_that_moved_since_the_screenshot():
    """GitHub answers 409 when the pinned commit is no longer the head. That is
    the branch-changed case and it must read as one."""
    from paratrooper.web import publish as pub

    handler, _ = _pr_transport(
        _pr(sha="c0ffee"), merge_status=409,
        merge_body={"message": "Head branch was modified. Review and try merging again."},
    )
    with _github(handler) as http, pytest.raises(PublishError, match="branch changed"):
        pub.merge_pull_request("o", "r", 5, token="t", sha="c0ffee", client=http)


def test_publish_route_shows_the_refusal_on_the_phone(client, monkeypatch):
    """A refusal reaches the phone as the 409 detail it already renders."""
    import paratrooper.web.app as app_mod

    monkeypatch.setenv("PARATROOPER_GITHUB_TOKEN", "tok")
    monkeypatch.setattr(
        app_mod, "get_pull_request",
        lambda *a, **kw: _pr(ref="main", full_name="AsteroidHunter/webpage"),
    )
    auth = {"Authorization": "Bearer tok"}
    r = client.post("/api/publish", headers=auth,
                    json={"thread_id": "d", "pr": "https://github.com/o/r/pull/3"})
    assert r.status_code == 409
    assert "not one of Paratrooper's own branches" in r.json()["detail"]


def test_the_pinboard_publish_route_still_merges(client, monkeypatch):
    """The other half of making the route conditional: on the profile that has
    one, a tap still merges the agent's own branch and still writes the published
    row the phone flips its button from."""
    import paratrooper.web.app as app_mod

    monkeypatch.setenv("PARATROOPER_GITHUB_TOKEN", "tok")
    merged: list = []
    monkeypatch.setattr(
        app_mod, "get_pull_request",
        lambda *a, **kw: _pr(ref="paratrooper/new-photo", full_name="AsteroidHunter/webpage"),
    )

    def fake_merge(owner, repo, number, *, token, sha):
        merged.append((owner, repo, number, sha))
        return {"sha": "merge-sha"}

    monkeypatch.setattr(app_mod, "merge_pull_request", fake_merge)

    auth = {"Authorization": "Bearer tok"}
    answer = client.post("/api/publish", headers=auth,
                         json={"thread_id": "d", "pr": "https://github.com/o/r/pull/7"})
    assert answer.status_code == 200
    assert answer.json() == {"merged": True, "sha": "merge-sha"}
    assert merged == [("AsteroidHunter", "webpage", 7, "head1")]
    rows = client.get("/api/thread/d", headers=auth).json()["messages"]
    assert [r["kind"] for r in rows] == ["published"]
    assert "published PR #7" in rows[0]["payload"]


# --- push (6.1) ---------------------------------------------------------------

def test_push_config_off_when_unset(monkeypatch):
    from paratrooper.web import push

    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.delenv("VAPID_SUBJECT", raising=False)
    assert push.config() is None  # feature is a no-op without VAPID
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "priv")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:a@b.c")
    cfg = push.config()
    assert cfg and cfg.subject == "mailto:a@b.c"
    assert push.notification_text("pr", EXAMPLE_TEXTS)
    assert push.notification_text("log", EXAMPLE_TEXTS) is None
    # screenshots buzz too (user decision 20260708, overturning the plan-era
    # behavior-preservation): a board preview is worth a notification on its own
    assert push.notification_text("screenshot", EXAMPLE_TEXTS)


def test_push_send_has_a_bounded_provider_wait(monkeypatch):
    from paratrooper.web import push

    sent = {}

    class Accepted:
        status_code = 201

    def accept(**kwargs):
        sent.update(kwargs)
        return Accepted()

    monkeypatch.setattr("pywebpush.webpush", accept)
    cfg = push.VapidConfig(private_key="private", subject="mailto:a@b.c")
    subscription = {"endpoint": "https://push.example/device", "keys": {}}
    assert push.send_push(subscription, "reply text", cfg)
    assert sent["timeout"] == push.PUSH_TIMEOUT_SECONDS
    assert sent["subscription_info"] is subscription


def test_push_timeout_is_logged_and_does_not_escape(monkeypatch, caplog):
    from paratrooper.web import push

    def time_out(**_kwargs):
        raise TimeoutError("endpoint token must not reach logs")

    monkeypatch.setattr("pywebpush.webpush", time_out)
    cfg = push.VapidConfig(private_key="private", subject="mailto:a@b.c")
    subscription = {"endpoint": "https://push.example/secret-device-token", "keys": {}}
    assert push.send_push(subscription, "reply text", cfg)
    assert "TimeoutError" in caplog.text
    assert "secret-device-token" not in caplog.text


def test_every_send_is_logged_under_a_fingerprint_never_the_endpoint(monkeypatch, caplog):
    """Reading the log has to answer WHICH address each push went to — that is
    how two sends per result (one into a rotated-away address Apple still
    accepts) becomes visible. The endpoint itself is a bearer capability and
    never appears; its fingerprint is stable, so two lines about one device
    match and two devices do not."""
    import logging

    from paratrooper.web import push

    class Accepted:
        status_code = 201

    monkeypatch.setattr("pywebpush.webpush", lambda **_kwargs: Accepted())
    cfg = push.VapidConfig(private_key="private", subject="mailto:a@b.c")
    old = {"endpoint": "https://push.example/old-secret-device-token", "keys": {}}
    new = {"endpoint": "https://push.example/new-secret-device-token", "keys": {}}

    with caplog.at_level(logging.INFO, logger="paratrooper.web.push"):
        assert push.send_push(old, "reply text", cfg)
        assert push.send_push(new, "reply text", cfg)
        assert push.send_push(old, "another reply", cfg)

    old_print = push.endpoint_fingerprint(old["endpoint"])
    new_print = push.endpoint_fingerprint(new["endpoint"])
    assert len(old_print) == 8 and old_print != new_print
    assert "secret-device-token" not in caplog.text
    assert "push.example" not in caplog.text
    accepted = [r.message for r in caplog.records if "accepted" in r.message]
    assert len(accepted) == 3
    assert [old_print in line for line in accepted] == [True, False, True]
    assert [new_print in line for line in accepted] == [False, True, False]


def test_a_gone_subscription_says_so_before_it_is_dropped(monkeypatch, caplog):
    import logging

    from paratrooper.web import push

    class Gone:
        status_code = 410
        text = "unsubscribed"

    def gone(**_kwargs):
        from pywebpush import WebPushException

        raise WebPushException("push failed", response=Gone())

    monkeypatch.setattr("pywebpush.webpush", gone)
    cfg = push.VapidConfig(private_key="private", subject="mailto:a@b.c")
    subscription = {"endpoint": "https://push.example/secret-device-token", "keys": {}}
    with caplog.at_level(logging.INFO, logger="paratrooper.web.push"):
        assert push.send_push(subscription, "reply text", cfg) is False
    fingerprint = push.endpoint_fingerprint(subscription["endpoint"])
    assert any("gone" in r.message and fingerprint in r.message for r in caplog.records)
    assert "secret-device-token" not in caplog.text


def test_dropping_a_dead_subscription_is_logged_by_fingerprint(tmp_path, monkeypatch, caplog):
    """The row leaving the database is its own line: a silent drop read exactly
    like a delivery that worked."""
    import json
    import logging

    from paratrooper.web import push
    from paratrooper.web.app import _maybe_push

    monkeypatch.setenv("VAPID_PRIVATE_KEY", "private")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:push@example.test")
    monkeypatch.setattr(push, "send_push", lambda *_args: False)  # gone

    async def scenario():
        state = _relay_state(tmp_path, object())
        endpoint = "https://push.example/secret-device-token"
        state.store.add_subscription(endpoint, json.dumps({"endpoint": endpoint}))
        with caplog.at_level(logging.INFO, logger="paratrooper.web.app"):
            await _maybe_push(state, "d", "done", "reply")
        assert state.store.subscriptions() == []
        fingerprint = push.endpoint_fingerprint(endpoint)
        assert any(
            "dropping push subscription" in r.message and fingerprint in r.message
            for r in caplog.records
        )
        assert "secret-device-token" not in caplog.text

    _run(scenario())


def test_terminal_push_uses_user_facing_message_excerpt():
    from paratrooper.web import push

    assert push.notification_text(
        "done", EXAMPLE_TEXTS, "  fading\n because\tthis worked  "
    ) == (
        "fading because this worked"
    )
    assert push.notification_text(
        "error", EXAMPLE_TEXTS, "  The update could not be completed.  "
    ) == (
        "The update could not be completed."
    )


def test_notification_excerpt_boundary_and_ellipsis_spacing():
    from paratrooper.web import push

    exact = "x" * push.NOTIFICATION_EXCERPT_CHARS
    # no ellipsis at the boundary
    assert push.notification_text("done", EXAMPLE_TEXTS, exact) == exact
    assert push.notification_text(
        "done", EXAMPLE_TEXTS, exact + "tail"
    ) == exact + " ..."

    # The cut lands on normalized whitespace: rstrip + one explicit normal
    # blank must produce exactly one space before the three dots.
    spaced = "x" * (push.NOTIFICATION_EXCERPT_CHARS - 1) + "    tail"
    excerpt = push.notification_text("done", EXAMPLE_TEXTS, spaced)
    assert excerpt == "x" * (push.NOTIFICATION_EXCERPT_CHARS - 1) + " ..."
    assert excerpt.endswith(" ...") and not excerpt.endswith("  ...")


def test_notification_text_fallbacks_and_special_kinds_are_preserved():
    """Which kinds notify is policy; what they SAY is this deployment's words.
    The excerpt behaviour around them is unchanged: a reply with words of its
    own is previewed, and the configured text is the fallback when it has none."""
    from paratrooper.web import push

    texts = EXAMPLE_TEXTS
    assert push.notification_text("done", texts, None) == texts.reply
    assert push.notification_text("done", texts, " \n\t ") == texts.reply
    assert push.notification_text("error", texts, {"detail": "not user-facing"}) == texts.error
    # the two pinboard artifacts keep their own wording, excerpt-free
    assert push.notification_text("screenshot", texts, "ignored") == texts.screenshot
    assert push.notification_text("pr", texts, "ignored") == texts.pr
    # a kind whose policy says it never notifies stays silent whatever it carries
    assert push.notification_text("log", texts, "ignored") is None
    assert push.notification_text("working", texts) is None
    assert push.notification_text("not-a-kind", texts) is None


def test_a_profile_without_an_artifact_never_pushes_about_it():
    """screenshot and pr describe things only a pinboard produces. A deployment
    that cannot produce one has no wording for it, and no wording means no
    banner rather than a banner reading None."""
    from paratrooper.web import push

    shared = push.NotificationTexts(reply="replied", error="broke")
    assert shared.screenshot is None and shared.pr is None
    assert push.notification_text("screenshot", shared, "x") is None
    assert push.notification_text("pr", shared, "x") is None
    # while the two shared kinds answer exactly as before
    assert push.notification_text("done", shared, None) == "replied"
    assert push.notification_text("error", shared, None) == "broke"


def test_the_app_state_takes_its_banner_wording_from_the_config(tmp_path):
    """Carried on the state, derived from the config, so there is no way to
    build a state whose banners disagree with the configuration it holds."""
    cfg = pinboard_config(tmp_path)
    state = AppState(
        config=cfg,
        store=ThreadStore(tmp_path / "t.sqlite"),
        queue=object(),
        coordinator=_FakeCoordinator(),
        inbox=DiskInbox(tmp_path / "inbox"),
    )
    assert state.notification_texts.reply == cfg.notifications.reply
    assert state.notification_texts.error == cfg.notifications.error
    assert state.notification_texts.screenshot == cfg.pinboard.notifications.screenshot
    assert state.notification_texts.pr == cfg.pinboard.notifications.pr
    state.store.close()


def test_subscription_store(tmp_path):
    store = ThreadStore(tmp_path / "t.sqlite")
    store.add_subscription("https://push/abc", '{"endpoint": "https://push/abc"}')
    store.add_subscription("https://push/abc", '{"endpoint": "https://push/abc", "v": 2}')  # upsert
    subs = store.subscriptions()
    assert len(subs) == 1 and subs[0]["v"] == 2
    store.remove_subscription("https://push/abc")
    assert store.subscriptions() == []


# --- app routes (TestClient, injected state, no Redis) ------------------------

class _FakeCoordinator:
    def __init__(self):
        self.calls = []

    async def handle_message(self, thread_id, text, attachments):
        self.calls.append((thread_id, text, attachments))
        return "buffered"

    async def job_finished(self, thread_id):
        pass

    def has_pending(self):
        return False  # holds no batches; linger tests inject state.render to reach this


def _config(tmp_path):
    """The paths config the app is built from, all under a throwaway root."""
    return pinboard_config(tmp_path, remote="https://github.com/AsteroidHunter/webpage.git")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "tok")
    cfg = _config(tmp_path)
    state = AppState(
        config=cfg,
        store=ThreadStore(tmp_path / "threads.sqlite"),
        queue=object(),  # not exercised by these routes
        coordinator=_FakeCoordinator(),
        inbox=DiskInbox(tmp_path / "inbox"),
    )
    app = create_app(injected=state)
    with TestClient(app) as c:
        yield c


def test_health_open(client):
    body = client.get("/api/health").json()
    assert body["ok"] is True and "version" in body


def test_health_names_the_profile_and_stays_public(client):
    """The phone cannot work the profile out for itself, and it needs to know
    before it presents a board preview or a Publish button. Public like the rest
    of this response: it names a deployment shape, not a person."""
    response = client.get("/api/health")  # no Authorization header
    assert response.status_code == 200
    body = response.json()
    assert body["profile"] == "pinboard"
    assert set(body) == {"ok", "version", "profile"}


# --- the upload expiry has two readers, and they must agree ------------------


def test_the_web_store_is_built_with_the_configured_expiry(tmp_path, monkeypatch):
    """A source saying one hour has to reach the blob store as 3600 seconds.
    The old module default was right for exactly one deployment."""
    import paratrooper.web.app as app_mod

    cfg = pinboard_config(tmp_path, uploads=Uploads(ttl_hours=1))
    built: list = []

    class _Redis:
        pass

    class _Queue:
        def __init__(self):
            self.r = _Redis()

    monkeypatch.setattr(app_mod, "load_config", lambda: cfg)
    monkeypatch.setattr(app_mod, "connect", lambda: _Redis())
    monkeypatch.setattr(app_mod, "JobQueue", lambda client: _Queue())
    monkeypatch.setattr(
        app_mod, "RedisInbox",
        lambda client, ttl: built.append(ttl) or DiskInbox(tmp_path / "ib"),
    )
    monkeypatch.setattr(app_mod, "drop_subscriptions_on_token_change", lambda store: None)
    monkeypatch.setattr(app_mod, "recover_unprocessed", _noop_async)
    monkeypatch.setattr(app_mod, "_linger_after_restart", _noop_async)
    monkeypatch.setattr(app_mod, "_result_relay", _noop_async)
    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "tok")

    with TestClient(create_app()):
        pass
    assert built == [3600]


def test_the_worker_store_is_built_with_the_same_configured_expiry(tmp_path):
    """The worker builds the shared store too, and its missing-photo message
    quotes the number back to the person. A worker left on a module default
    would tell someone the wrong length of time."""
    from paratrooper.web.worker_runner import Worker

    class _Queue:
        def __init__(self):
            self.r = _FakeRedis()

    for hours in (1, 24, 168):
        cfg = pinboard_config(tmp_path, uploads=Uploads(ttl_hours=hours))
        assert Worker(_Queue(), config=cfg).inbox.ttl == hours * 3600


def test_the_missing_photo_message_quotes_the_configured_expiry(tmp_path):
    """The wording is checkable rather than guessable, and the number in it has
    to be this deployment's own."""
    from paratrooper.web.models import JobMessage
    from paratrooper.web.worker_runner import Worker

    published: list = []

    class _Queue:
        def __init__(self):
            self.r = _FakeRedis()

        async def publish_result(self, thread_id, result):
            published.append(result)

    cfg = pinboard_config(tmp_path, uploads=Uploads(ttl_hours=1))
    w = Worker(_Queue(), config=cfg)
    msg = JobMessage(job_id="j1", thread_id="d", text="add this",
                     attachments=[_aged_key(2 * 3600)])  # past a one-hour expiry
    _run(w._run_one(msg))
    err = next(r for r in published if r.kind == "error")
    assert "older than 1 hours" in str(err.payload)
    assert "24" not in str(err.payload)


# --- malformed credentials are refused, not crashed on ------------------------

def test_a_high_byte_in_the_sign_in_header_is_the_same_401_as_a_wrong_token(client, caplog):
    """A wrong token is a quiet 401. A token with a byte outside ASCII in it was
    a 500 with a traceback, because the constant-time compare refuses to answer
    about such a string at all. Same request, same answer, either way."""
    import logging

    with caplog.at_level(logging.ERROR):
        # sent as raw bytes, the way a request carries them: a header is bytes
        # on the wire and the server decodes it latin-1, so any byte at all can
        # reach the compare
        for value in (
            b"Bearer caf\xe9",
            b"Bearer \xff\xfe\x80",
            b"Bearer \x00tok",
            b"caf\xe9",          # not even a bearer header
            b"Bearer ",
            b"Bearer \xc3\xa9",  # utf-8 bytes, which decode to two characters
        ):
            for route in ("/api/auth/check", "/api/thread/d"):
                answer = client.get(route, headers={b"Authorization": value})
                assert answer.status_code == 401, (route, value)
    assert "Traceback" not in caplog.text
    assert "TypeError" not in caplog.text
    # the real token still passes, so the gate did not simply start saying no
    assert client.get("/api/auth/check", headers={"Authorization": "Bearer tok"}).status_code == 204


def test_a_high_byte_in_the_image_token_is_refused_the_same_way(client, caplog):
    """The thumbnail reads carry the token in the query string (an <img src>
    cannot set a header), so they meet the same bytes."""
    import logging

    with caplog.at_level(logging.ERROR):
        for token in ("café", "ÿþ", "tok "):
            r = client.get("/api/thumb/whatever.png", params={"token": token})
            assert r.status_code == 401, token
    assert "Traceback" not in caplog.text


def test_the_socket_checks_the_token_before_it_reads_anything_else(client):
    """A handshake nobody has authenticated must close, not raise. The catch-up
    number is parsed only after the token has passed."""
    from starlette.websockets import WebSocketDisconnect

    for query in (
        "token=wrong&since=not-a-number",
        "token=caf%C3%A9&since=nonsense",
        "since=nonsense",                       # no token at all
        "token=tok%00&since=%2D%2D",
    ):
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(f"/ws?{query}") as sock:
                sock.receive_json()
        assert refused.value.code == 4401, query

    # and the authenticated handshake still opens and replays
    _seed(client.app.state.app_state.store, "d", 1)
    with client.websocket_connect("/ws?token=tok&thread=d&since=0") as sock:
        assert sock.receive_json()["payload"] == "m0"


# --- upload limits ------------------------------------------------------------

def test_image_kind_reads_the_bytes_not_the_name():
    from paratrooper.web.uploads import image_kind

    assert image_kind(_png_bytes()) == "png"
    assert image_kind(b"\xff\xd8\xff\xe0rest of a jpeg") == "jpeg"
    assert image_kind(b"GIF89a....") == "gif"
    assert image_kind(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"
    assert image_kind(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00") == "heif"
    # and the things that only claim to be images
    assert image_kind(b"plain text") is None
    assert image_kind(b"") is None
    assert image_kind(b"<?php echo 1; ?>") is None
    assert image_kind(b"\x00\x00\x00\x18ftypqt  ") is None  # a video box, not a photo


def test_upload_refuses_anything_that_is_not_a_photo(client):
    auth = {"Authorization": "Bearer tok"}
    refused = client.post(
        "/api/upload", headers=auth,
        # named and declared as a png, and none of that is what is checked
        files={"file": ("innocent.png", b"#!/bin/sh\nrm -rf /", "image/png")},
    )
    assert refused.status_code == 415
    assert refused.json()["detail"] == (
        "That is not a photo I can open, so it was not sent. Send a JPEG, PNG or HEIC."
    )


def test_upload_refuses_anything_over_the_cap_before_storing_it(client, monkeypatch):
    from paratrooper.web import app as app_mod

    auth = {"Authorization": "Bearer tok"}
    stored: list = []
    monkeypatch.setattr(
        client.app.state.app_state.inbox, "put",
        lambda key, content: stored.append(key),  # noqa: ARG005
    )
    # a real png, past the cap: the bytes are an image, and it still refuses
    monkeypatch.setattr(app_mod, "MAX_UPLOAD_BYTES", 1024)
    big = _png_bytes(size=(400, 400))
    assert len(big) > 1024
    refused = client.post(
        "/api/upload", headers=auth, files={"file": ("big.png", big, "image/png")}
    )
    assert refused.status_code == 413
    assert "not sent" in refused.json()["detail"]
    assert stored == []  # nothing reached the store, which never evicts


def test_the_cap_is_one_number_and_a_good_photo_still_goes_through(client):
    from paratrooper.web.uploads import MAX_UPLOAD_BYTES

    assert MAX_UPLOAD_BYTES == 25 * 1024 * 1024
    auth = {"Authorization": "Bearer tok"}
    ok = client.post(
        "/api/upload", headers=auth, files={"file": ("photo.jpg", _png_bytes(), "image/jpeg")}
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["size"] == len(_png_bytes()) and body["inbox_key"].endswith(".jpg")


# --- security headers ---------------------------------------------------------

def test_style_hashes_name_every_inline_block_in_document_order(tmp_path):
    """The built page inlines two style blocks (the loading page, and the whole
    stylesheet the build folds in). Both are named, by the bytes the browser
    hashes."""
    import base64
    import hashlib

    from paratrooper.web.headers import style_hashes

    page = tmp_path / "index.html"
    page.write_text("<head><style>a{color:red}</style>\n<style>b{color:blue}</style></head>")
    expected = [
        f"'sha256-{base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()}'"
        for block in ("a{color:red}", "b{color:blue}")
    ]
    assert style_hashes(page) == expected
    # a build this cannot read gets a policy with no hashes rather than a
    # policy with a hole in it
    assert style_hashes(tmp_path / "not-there.html") == []


def test_the_policy_allows_what_the_app_does_and_nothing_more():
    from paratrooper.web.headers import content_security_policy

    policy = content_security_policy(["'sha256-abc'"])
    directives = dict(
        (part.split(" ", 1) + [""])[:2] for part in
        (p.strip() for p in policy.split(";"))
    )
    assert directives["default-src"] == "'self'"
    assert directives["frame-ancestors"] == "'none'"
    assert directives["object-src"] == "'none'"
    # the bundle is a file; nothing inline may run as script, ever
    assert directives["script-src"] == "'self'"
    assert "unsafe-inline" not in directives["script-src"]
    assert "unsafe-eval" not in policy
    # the two style blocks are named, not waved through
    assert directives["style-src"] == "'self' 'sha256-abc'"
    # what the app actually needs: local photos, the base64 screenshots, the
    # blob previews the composer makes, the socket and API on this origin,
    # the manifest and the service worker
    assert directives["img-src"] == "'self' data: blob:"
    assert directives["connect-src"] == "'self'"
    assert directives["manifest-src"] == "'self'"
    assert directives["worker-src"] == "'self'"


def test_every_response_carries_the_policy(client):
    """One layer, so it is on the page, on an API answer and on a refusal
    alike — a header that arrives only on the routes somebody remembered is not
    a policy."""
    from paratrooper.web.headers import PERMISSIONS_POLICY

    auth = {"Authorization": "Bearer tok"}
    for response in (
        client.get("/api/health"),
        client.get("/api/thread/d", headers=auth),
        client.get("/api/thread/d"),  # 401
    ):
        headers = response.headers
        assert "frame-ancestors 'none'" in headers["content-security-policy"]
        assert headers["x-frame-options"] == "DENY"
        assert headers["referrer-policy"] == "no-referrer"
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["permissions-policy"] == PERMISSIONS_POLICY
    assert "camera=()" in PERMISSIONS_POLICY and "geolocation=()" in PERMISSIONS_POLICY


def test_the_socket_still_opens_under_the_header_layer(client):
    """The layer is plain ASGI so it cannot come between the socket and its
    handler. Proof, not reasoning: a socket that opens and replays."""
    store = client.app.state.app_state.store
    _seed(store, "d", 2)
    with client.websocket_connect("/ws?token=tok&thread=d&since=0") as sock:
        assert sock.receive_json()["payload"] == "m0"


# --- the repository the phone is allowed to link to ---------------------------

def test_config_route_names_the_configured_repository(client):
    auth = {"Authorization": "Bearer tok"}
    assert client.get("/api/config").status_code == 401
    body = client.get("/api/config", headers=auth).json()
    assert body == {"repo_url": "https://github.com/AsteroidHunter/webpage"}


def test_config_route_says_null_when_no_remote_is_configured(client):
    auth = {"Authorization": "Bearer tok"}
    # a profile with no repository at all answers the same way
    state = client.app.state.app_state
    state.config = dataclasses.replace(state.config, pinboard=None)
    assert client.get("/api/config", headers=auth).json() == {"repo_url": None}


# --- the plain profile's web service -----------------------------------------


@pytest.fixture
def plain_client(tmp_path, monkeypatch):
    """The same injected-state harness, on a plain deployment."""
    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "tok")
    state = AppState(
        config=plain_config(tmp_path),
        store=ThreadStore(tmp_path / "threads.sqlite"),
        queue=object(),
        coordinator=_FakeCoordinator(),
        inbox=DiskInbox(tmp_path / "inbox"),
    )
    app = create_app(injected=state)
    with TestClient(app) as c:
        yield c


def test_publish_is_not_registered_at_all_on_plain(plain_client, client):
    """Not a handler that refuses: an address the service does not have.

    A plain deployment has no site to merge into, so the route is never built.
    What a tap gets back is whatever the router says about an address with no
    route on it, which is the same answer as any other unknown api path: 404
    bare, or 405 on a service that also serves the built phone app, because the
    static mount at "/" then matches the path and refuses the method. Either way
    nothing checked a token, nothing read the merge credential and nothing
    reached GitHub, which is the part that matters.
    """
    auth = {"Authorization": "Bearer tok"}
    body = {"thread_id": "d", "pr": "1"}
    answer = plain_client.post("/api/publish", headers=auth, json=body)
    unknown = plain_client.post("/api/no-such-route", headers=auth, json=body)
    assert answer.status_code == unknown.status_code
    assert answer.status_code in (404, 405)
    # and an unauthenticated request gets exactly the same answer: there is no
    # dependency to run, because there is no route to depend on anything
    assert plain_client.post("/api/publish", json=body).status_code == answer.status_code
    assert "/api/publish" not in {route.path for route in plain_client.app.routes}
    # and the full deployment still has it, one profile over
    assert "/api/publish" in {route.path for route in client.app.routes}


def test_health_names_the_plain_profile(plain_client):
    body = plain_client.get("/api/health").json()
    assert body["profile"] == "plain"
    assert set(body) == {"ok", "version", "profile"}


def test_the_config_route_reports_no_repository_on_plain(plain_client):
    """Registered on both profiles, authenticated on both, and explicit: a plain
    deployment has no repository, so the phone is told to link nothing."""
    assert plain_client.get("/api/config").status_code == 401
    body = plain_client.get("/api/config", headers={"Authorization": "Bearer tok"}).json()
    assert body == {"repo_url": None}


def test_plain_push_wording_is_the_two_shared_texts_only(tmp_path):
    """A plain deployment has no board preview and no pull request, so it has no
    wording for either, and no wording means no banner rather than a banner
    reading None."""
    cfg = plain_config(tmp_path)
    state = AppState(
        config=cfg,
        store=ThreadStore(tmp_path / "t.sqlite"),
        queue=object(),
        coordinator=_FakeCoordinator(),
        inbox=DiskInbox(tmp_path / "inbox"),
    )
    texts = state.notification_texts
    assert (texts.reply, texts.error) == (cfg.notifications.reply, cfg.notifications.error)
    assert texts.screenshot is None and texts.pr is None
    assert push.notification_text("done", texts, None) == cfg.notifications.reply
    assert push.notification_text("error", texts, None) == cfg.notifications.error
    for artifact in ("screenshot", "pr"):
        assert push.notification_text(artifact, texts, "anything") is None
    state.store.close()


def test_a_plain_send_and_history_round_trip_unchanged(plain_client):
    """The chat itself is the same chat: the send path, the stored frame and the
    history read do not know which profile they are on."""
    auth = {"Authorization": "Bearer tok"}
    sent = plain_client.post(
        "/api/send", headers=auth, json={"thread_id": "d", "text": "hello there"}
    )
    assert sent.status_code == 200
    body = sent.json()
    assert body["payload"] == "hello there" and body["seq"] >= 1
    rows = plain_client.get("/api/thread/d", headers=auth).json()["messages"]
    assert [r["payload"] for r in rows] == ["hello there"]


def test_the_plain_worker_runs_a_job_without_touching_github(tmp_path, monkeypatch):
    """The worker loop on plain: no boot clone, no installation token, no App
    read, and the local scratch copy of each photo still deleted while the shared
    blob is left to its own expiry."""
    from paratrooper.web import worker_runner
    from paratrooper.web.models import JobMessage

    published: list = []
    shared: dict[str, bytes] = {}

    class _Queue:
        def __init__(self):
            self.r = _FakeRedis()

        async def publish_result(self, thread_id, result):
            published.append(result)

    def _forbidden(name):
        def boom(*args, **kwargs):
            raise AssertionError(f"the plain worker reached for {name}")

        return boom

    monkeypatch.setattr(worker_runner, "installation_token", _forbidden("installation_token"))
    monkeypatch.setattr(worker_runner, "SiteRepo", _forbidden("SiteRepo"))

    ran: list = []

    async def fake_run_job(job, *, config, auth_mode=None, on_event=None):
        ran.append((job.job_id, config.profile, list(job.attachments)))
        await on_event({"job_id": job.job_id, "kind": "done", "payload": "hi back"})
        return None

    monkeypatch.setattr(worker_runner, "run_job", fake_run_job)

    cfg = plain_config(tmp_path)
    worker = Worker(_Queue(), config=cfg)
    key = new_key("p.png")
    shared[key] = b"\x89PNG\r\n\x1a\npretend"
    _run(worker.inbox.put(key, shared[key]))

    # the boot: a plain worker never clones, so run()'s first step is skipped
    assert cfg.is_pinboard is False
    _run(worker._run_one(JobMessage(job_id="j1", thread_id="d", text="look",
                                    attachments=[key])))

    assert ran == [("j1", "plain", [key])]
    assert [r.kind for r in published] == ["working", "done"]
    # the local materialized copy is gone, and the shared blob is not
    assert not (cfg.require_inbox() / key).exists()
    assert _run(worker.inbox.get(key)) == shared[key]


def test_the_plain_worker_boot_skips_the_clone_and_still_serves(tmp_path, monkeypatch):
    """`Worker.run()` opens with the boot clone on pinboard. On plain that call
    must not happen at all, rather than happen and fail."""
    from paratrooper.web.worker_runner import Worker

    class _Queue:
        def __init__(self):
            self.r = _FakeRedis()
            self.asked = 0
            self.worker = None

        async def dequeue(self, timeout=5):
            self.asked += 1
            await asyncio.sleep(0)  # a real dequeue yields; a busy loop would not
            if self.asked >= 3:  # idle three times, then ask the loop to stop
                self.worker._shutting_down = True
            return None

        async def subscribe_interrupts(self):
            await asyncio.sleep(3600)  # nothing interrupts in this scenario
            if False:
                yield

        async def requeue_front(self, msg):
            raise AssertionError("nothing was in flight")

    queue = _Queue()
    worker = Worker(queue, config=plain_config(tmp_path))
    queue.worker = worker
    worker._bootstrap_checkout = lambda: (_ for _ in ()).throw(
        AssertionError("a plain worker tried to clone a repository")
    )

    _run(worker.run(idle_timeout=0))
    assert queue.asked >= 3  # the loop really ran, without the clone


class _ListRedis(_FakeRedis):
    """A Redis whose job list is a plain Python list: `brpop` pops the next
    raw job, and asks the worker holding it to stop once the list is empty."""

    def __init__(self, raws):
        super().__init__()
        self.raws = list(raws)
        self.worker = None

    async def brpop(self, key, timeout=0):
        await asyncio.sleep(0)  # a real brpop yields; a busy loop would not
        if self.raws:
            return key, self.raws.pop(0)
        self.worker._shutting_down = True
        return None


def test_the_worker_loop_logs_and_skips_a_job_it_cannot_read(tmp_path, monkeypatch, caplog):
    """A job queued by a web service on another build can fail to parse. It is
    already off the list, so the loop logs which fields were wrong (never their
    values, since a job carries the owner's words), skips it, and serves the
    next job. Nothing is published for it and nothing is put back."""
    import json
    import logging

    from paratrooper.web import worker_runner
    from paratrooper.web.models import JobMessage
    from paratrooper.web.queue import JobQueue

    private = "the owner's private words"
    raws = [
        "not json at all " + private,
        json.dumps({"job_id": "n1", "thread_id": "c1", "type": "someday", "text": private}),
        json.dumps({"thread_id": "c1", "text": private}),
        json.dumps(
            {"job_id": "n2", "thread_id": "c1", "attachments": "photo.png", "text": private}
        ),
        JobMessage(job_id="ok", thread_id="c2", text="hi").model_dump_json(),
    ]
    published: list = []
    requeued: list = []

    class _Queue(JobQueue):
        async def publish_result(self, thread_id, result):
            published.append(result)

        async def requeue_front(self, job):
            requeued.append(job)

        async def subscribe_interrupts(self):
            await asyncio.sleep(3600)  # nothing interrupts in this scenario
            if False:
                yield

    ran: list = []

    async def fake_run_job(job, *, config, auth_mode=None, on_event=None):
        ran.append(job.job_id)
        await on_event({"job_id": job.job_id, "kind": "done", "payload": "hi back"})
        return None

    monkeypatch.setattr(worker_runner, "run_job", fake_run_job)

    redis_fake = _ListRedis(raws)
    worker = Worker(_Queue(redis_fake), config=plain_config(tmp_path))
    redis_fake.worker = worker  # the fake stops the loop once the list runs out

    with caplog.at_level(logging.WARNING, logger="paratrooper.web.worker_runner"):
        _run(worker.run(idle_timeout=0))

    assert ran == ["ok"]
    assert [r.kind for r in published] == ["working", "done"]
    assert caplog.text.count("cannot read") == 4
    assert private not in caplog.text
    assert requeued == []


def test_auth_required(client):
    assert client.post("/api/send", json={"thread_id": "d", "text": "hi"}).status_code == 401
    assert client.get("/api/thread/d").status_code == 401


def test_auth_check(client):
    # the sign-in screen's question: 204 for the token, 401 for anything else.
    # It carries no body — the status IS the answer
    ok = client.get("/api/auth/check", headers={"Authorization": "Bearer tok"})
    assert ok.status_code == 204
    assert ok.content == b""
    assert client.get("/api/auth/check").status_code == 401
    wrong = client.get("/api/auth/check", headers={"Authorization": "Bearer wrong"})
    assert wrong.status_code == 401
    # and it is a read: asking twice answers the same, and changes nothing
    assert client.get("/api/auth/check", headers={"Authorization": "Bearer tok"}).status_code == 204


def test_upload_and_send_flow(client):
    auth = {"Authorization": "Bearer tok"}
    up = client.post(
        "/api/upload", headers=auth, files={"file": ("p.png", _png_bytes(), "image/png")}
    )
    assert up.status_code == 200
    assert up.json()["expires_in"] == client.app.state.app_state.config.uploads.ttl_seconds
    key = up.json()["inbox_key"]
    assert key.endswith(".png")

    sent = client.post(
        "/api/send", headers=auth,
        json={"thread_id": "d", "text": "add it", "attachments": [key]},
    )
    body = sent.json()
    assert body["status"] == "buffered" and body["seq"] >= 1
    calls = client.app.state.app_state.coordinator.calls
    assert calls == [("d", "add it", [key])]

    # the user message was persisted and is fetchable
    rows = client.get("/api/thread/d", headers=auth).json()["messages"]
    assert rows[-1]["role"] == "user" and rows[-1]["payload"] == "add it"


def _seed(store, thread_id, n, prefix="m"):
    return [
        store.add_message(ThreadEvent(
            thread_id=thread_id, role="user", payload=f"{prefix}{i}",
            ts="2026-07-07T00:00:00+00:00",
        ))
        for i in range(n)
    ]


def test_messages_page_paginates_backwards(tmp_path):
    store = ThreadStore(tmp_path / "t.sqlite")
    _seed(store, "other", 3)  # global AUTOINCREMENT: other threads shift seqs
    seqs = _seed(store, "d", 10)

    newest = store.messages_page("d", limit=4)
    assert [m.payload for _, m in newest] == ["m6", "m7", "m8", "m9"]  # oldest-first
    older = store.messages_page("d", before_seq=newest[0][0], limit=4)
    assert [m.payload for _, m in older] == ["m2", "m3", "m4", "m5"]
    first = store.messages_page("d", before_seq=older[0][0], limit=4)
    assert [m.payload for _, m in first] == ["m0", "m1"]
    assert store.messages_page("d", before_seq=seqs[0]) == []  # top reached


def test_history_route_and_cursor_stability(client):
    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    seqs = _seed(store, "d", 6)

    assert client.get("/api/history/d", params={"before": seqs[3]}).status_code == 401
    page = client.get(
        "/api/history/d", headers=auth, params={"before": seqs[3], "limit": 2}
    ).json()["messages"]
    assert [m["payload"] for m in page] == ["m1", "m2"]

    # live rows arriving after a page is cut don't disturb either cursor:
    # the same ?before page is identical, and ?since still yields only the new row
    new_seq = store.add_message(ThreadEvent(
        thread_id="d", role="agent", payload="fresh", ts="2026-07-07T00:00:01+00:00", kind="done",
    ))
    again = client.get(
        "/api/history/d", headers=auth, params={"before": seqs[3], "limit": 2}
    ).json()["messages"]
    assert again == page
    since = client.get(f"/api/thread/d?since={seqs[-1]}", headers=auth).json()["messages"]
    assert [m["seq"] for m in since] == [new_seq]


def test_ws_fresh_login_gets_bounded_window(client):
    store = client.app.state.app_state.store
    _seed(store, "d", 60)
    with client.websocket_connect("/ws?token=tok&thread=d&since=0") as sock:
        first = sock.receive_json()
        assert first["payload"] == "m10"  # 60 rows, window of 50 -> starts at m10
        for i in range(11, 60):
            assert sock.receive_json()["payload"] == f"m{i}"


def test_ws_dropped_during_catch_up_is_cleaned_up(client):
    """A socket that drops while the server is replaying what it missed used to
    skip the cleanup: its id and socket object stayed in the tables until the
    server restarted. The handler is driven directly with a socket whose send
    raises on the first replayed frame, so nothing depends on a test client's
    close reaching the server loop in time."""
    from starlette.websockets import WebSocketDisconnect

    state = client.app.state.app_state
    _seed(state.store, "d", 3)
    endpoint = next(r.endpoint for r in client.app.routes if getattr(r, "path", "") == "/ws")

    class DroppingSocket:
        def __init__(self):
            self.query_params = {"token": "tok", "thread": "d", "since": "0", "client": "mac1"}
            self.sent = 0

        async def accept(self):
            pass

        async def send_json(self, _frame):
            self.sent += 1
            raise WebSocketDisconnect(1006)

        async def receive_text(self):  # never reached: the replay dies first
            raise AssertionError("the loop must not start after a failed replay")

    for _ in range(3):
        sock = DroppingSocket()
        asyncio.run(endpoint(sock))
        assert sock.sent == 1
        assert state.sockets.get("d", set()) == set()
        assert sock not in state.clients
        assert sock not in state.presence


def _png_bytes(size=(640, 480), color=(200, 60, 60)) -> bytes:
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def test_make_thumbnail_downscales_reports_dims_and_rejects_non_images():
    from PIL import Image

    from paratrooper.web.thumbs import THUMB_EDGE, make_thumbnail

    result = make_thumbnail(_png_bytes())
    assert result is not None
    data, w, h = result
    from io import BytesIO

    im = Image.open(BytesIO(data))
    assert im.format == "WEBP" and max(im.size) <= THUMB_EDGE
    assert (w, h) == im.size  # the reported dims ARE the stored preview's dims
    assert make_thumbnail(b"not an image") is None


# --- blurhash (the Signal-style placeholder) ----------------------------------

def _rgb_solid(w, h, colour) -> bytes:
    return bytes(v for _ in range(w * h) for v in colour)


def _rgb_ramp(w, h) -> bytes:
    return bytes(
        v for y in range(h) for x in range(w)
        for v in ((x * 7) % 256, (y * 13) % 256, ((x + y) * 3) % 256)
    )


def test_blurhash_matches_the_reference_implementation():
    """Golden vectors, and the only thing that makes this encoder worth
    vendoring: every expected string below came out of woltapp/blurhash's own
    C reference (C/encode.c + C/common.h, compiled and fed the identical
    pixel buffer), not out of this implementation. A hash that decodes to the
    wrong thing on a phone is worse than no hash, so "it returned a string" is
    not the bar."""
    from paratrooper.web.blurhash import encode

    assert encode(_rgb_solid(5, 4, (18, 52, 200)), 5, 4) == "Ll27GZkIfQkIkJfnfQfnfQfQfQfQ"
    assert encode(_rgb_ramp(21, 13), 21, 13) == "LK9k7l7DsVbtqMWEjue;f~fkfQfj"
    assert encode(_rgb_ramp(21, 13), 21, 13, 1, 1) == "009k7l"  # DC only, no AC terms
    assert encode(_rgb_ramp(6, 9), 6, 9, 3, 2) == "B72QoVTXWol^a3a|"


def test_blurhash_shape_and_bad_input():
    """4x3 components is what rides to the client: 28 characters, and the
    first one encodes the component counts so a decoder can read them back."""
    from paratrooper.web.blurhash import encode

    h = encode(_rgb_ramp(20, 20), 20, 20)
    # size flag + AC scale + 4-char DC + two chars per AC term
    assert len(h) == 1 + 1 + 4 + 2 * (4 * 3 - 1) == 28
    size_flag = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz".index(h[0])
    assert (size_flag % 9 + 1, size_flag // 9 + 1) == (4, 3)

    with pytest.raises(ValueError):
        encode(_rgb_ramp(4, 4), 4, 4, 0, 3)  # components are 1..9
    with pytest.raises(ValueError):
        encode(_rgb_ramp(4, 4), 8, 8)  # buffer smaller than the claimed size


def test_image_blurhash_reads_encoded_bytes_and_survives_junk():
    """The store hands this webp bytes, not pixels. Anything that will not
    decode comes back None rather than raising: a broken preview must not be
    able to take a photo out of the chat."""
    from paratrooper.web.thumbs import image_blurhash, make_thumbnail

    thumb, _, _ = make_thumbnail(_png_bytes(size=(400, 300)))
    got = image_blurhash(thumb)
    assert got is not None and len(got) == 28
    assert image_blurhash(b"not an image") is None
    assert image_blurhash(b"") is None


def test_thumbnail_store_roundtrip(tmp_path):
    store = ThreadStore(tmp_path / "t.sqlite")
    store.add_thumbnail("inbox/abc.png", b"webpbytes", ts="2026-07-07T00:00:00+00:00")
    data, ctype = store.thumbnail("inbox/abc.png")
    assert data == b"webpbytes" and ctype == "image/webp"
    assert store.thumbnail("inbox/missing.png") is None


def test_thumb_dims_roundtrip_and_legacy_null(tmp_path):
    store = ThreadStore(tmp_path / "t.sqlite")
    store.add_thumbnail("a.png", b"x", ts="t", width=320, height=240)
    store.add_thumbnail("legacy.png", b"y", ts="t")  # pre-dims row: no sizes
    dims = store.thumb_dims(["a.png", "legacy.png", "missing.png"])
    assert dims == {"a.png": (320, 240)}
    assert store.thumb_dims([]) == {}


# --- heal on read: a photo is never allowed to have no size -------------------

def _meta_row(store, key):
    row = store._conn.execute(
        "SELECT width, height, blurhash FROM attachments WHERE key=?", (key,)
    ).fetchone()
    return (row["width"], row["height"], row["blurhash"])


def test_thumb_meta_heals_missing_size_and_blurhash_and_persists(tmp_path):
    """The squish bug's root: a preview stored before the size columns existed
    ships no dims, the client falls back to a fixed 4:3 box, and a portrait
    photo opens out of a landscape crop. A one-time boot repair was supposed to
    fix those and nobody could tell whether it had, so the answer is not to
    depend on a repair at all: the first read of a row measures it, answers
    with the truth, and writes it back."""
    from paratrooper.web.thumbs import make_thumbnail

    store = ThreadStore(tmp_path / "heal.sqlite")
    thumb, w, h = make_thumbnail(_png_bytes(size=(800, 500)))
    store.add_thumbnail("legacy.webp", thumb, ts="t")  # no dims, no blurhash

    assert _meta_row(store, "legacy.webp") == (None, None, None)  # before
    assert store.thumb_dims(["legacy.webp"]) == {}  # nothing on file to answer with

    meta = store.thumb_meta(["legacy.webp"])["legacy.webp"]
    assert (meta.width, meta.height) == (w, h)  # the real shape, measured now
    assert meta.blurhash is not None and len(meta.blurhash) == 28

    # and it stuck: the row itself now carries both, so the next read is a
    # plain SELECT
    assert _meta_row(store, "legacy.webp") == (w, h, meta.blurhash)


def test_thumb_meta_second_read_does_no_measuring(tmp_path, monkeypatch):
    """Healed once, healed forever. Proven by making measuring impossible on
    the way back in: if the second read still answers, it read the columns."""
    from paratrooper.web import db as db_mod
    from paratrooper.web.thumbs import make_thumbnail

    store = ThreadStore(tmp_path / "once.sqlite")
    thumb, w, h = make_thumbnail(_png_bytes(size=(640, 480)))
    store.add_thumbnail("k.webp", thumb, ts="t")
    first = store.thumb_meta(["k.webp"])["k.webp"]

    def _boom(_data):
        raise AssertionError("second read must not measure anything")

    monkeypatch.setattr(db_mod, "image_dims", _boom)
    monkeypatch.setattr(db_mod, "image_blurhash", _boom)
    assert store.thumb_meta(["k.webp"])["k.webp"] == first
    assert (first.width, first.height) == (w, h)


def test_thumb_meta_heals_a_portrait_photo_as_portrait(tmp_path):
    """The actual complaint: portrait photos drawn into a landscape frame.
    A tall preview with no recorded size must come back tall."""
    from paratrooper.web.thumbs import make_thumbnail

    store = ThreadStore(tmp_path / "tall.sqlite")
    portrait, pw, ph = make_thumbnail(_png_bytes(size=(480, 640)))
    landscape, lw, lh = make_thumbnail(_png_bytes(size=(800, 500)))
    store.add_thumbnail("tall.webp", portrait, ts="t")
    store.add_thumbnail("wide.webp", landscape, ts="t")

    meta = store.thumb_meta(["tall.webp", "wide.webp"])
    assert (meta["tall.webp"].width, meta["tall.webp"].height) == (pw, ph)
    assert meta["tall.webp"].height > meta["tall.webp"].width  # portrait stays portrait
    assert (meta["wide.webp"].width, meta["wide.webp"].height) == (lw, lh)
    assert meta["wide.webp"].width > meta["wide.webp"].height


def test_thumb_meta_survives_an_undecodable_preview(tmp_path, caplog):
    """One unreadable blob must never fail the read that touched it, or take
    its neighbours down with it: it is simply absent from the answer (the
    client's fixed-ratio fallback exists for exactly that row) and it says so
    in the log instead of raising."""
    import logging

    from paratrooper.web.thumbs import make_thumbnail

    store = ThreadStore(tmp_path / "junk.sqlite")
    good, w, h = make_thumbnail(_png_bytes(size=(300, 200)))
    store.add_thumbnail("junk.webp", b"not an image at all", ts="t")
    store.add_thumbnail("good.webp", good, ts="t")

    with caplog.at_level(logging.INFO, logger="paratrooper.web.db"):
        meta = store.thumb_meta(["junk.webp", "good.webp", "never-stored.webp"])
    assert "junk.webp" not in meta and "never-stored.webp" not in meta
    assert (meta["good.webp"].width, meta["good.webp"].height) == (w, h)
    assert _meta_row(store, "junk.webp") == (None, None, None)  # keeps its NULLs
    assert any("junk.webp" in r.message for r in caplog.records)  # and says why

    # a row with sizes on file but bytes that will not encode still answers
    # with those sizes, just without a blurhash
    store.add_thumbnail("halfjunk.webp", b"still not an image", ts="t", width=12, height=34)
    half = store.thumb_meta(["halfjunk.webp"])["halfjunk.webp"]
    assert (half.width, half.height, half.blurhash) == (12, 34, None)


def test_thumb_meta_read_survives_a_failing_write(tmp_path, monkeypatch):
    """The write-back is an optimisation, not a precondition. If the UPDATE
    itself blows up, the reader still gets the measured truth for this photo
    and the next read simply measures again."""
    import sqlite3

    from paratrooper.web.thumbs import make_thumbnail

    store = ThreadStore(tmp_path / "nowrite.sqlite")
    thumb, w, h = make_thumbnail(_png_bytes(size=(640, 480)))
    store.add_thumbnail("k.webp", thumb, ts="t")

    class _NoUpdates:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *a, **kw):
            if sql.lstrip().upper().startswith("UPDATE"):
                raise sqlite3.OperationalError("disk I/O error")
            return self._conn.execute(sql, *a, **kw)

        def commit(self):
            return self._conn.commit()

    monkeypatch.setattr(store, "_conn", _NoUpdates(store._conn))
    meta = store.thumb_meta(["k.webp"])["k.webp"]
    assert (meta.width, meta.height) == (w, h)
    assert meta.blurhash is not None


def test_history_frames_carry_attachment_dims(client):
    auth = {"Authorization": "Bearer tok"}
    up = client.post(
        "/api/upload", headers=auth, files={"file": ("p.png", _png_bytes(), "image/png")}
    )
    key = up.json()["inbox_key"]
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "dimt", "text": "pic", "attachments": [key]},
    )
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "dimt", "text": "words only", "attachments": []},
    )
    rows = client.get("/api/thread/dimt", headers=auth).json()["messages"]
    msg = next(m for m in rows if m.get("attachments"))
    dims = msg["attachment_dims"]
    assert len(dims) == 1 and dims[0] is not None
    w, h = dims[0]
    assert w > 0 and h > 0  # the client reserves the image box from these
    # text-only events carry no dims field at all
    textual = next(m for m in rows if not m.get("attachments"))
    assert "attachment_dims" not in textual
    assert "attachment_blurhashes" not in textual


def test_history_frames_carry_attachment_blurhashes(client):
    """Every photo frame ships a blurhash next to its size, index-aligned with
    ``attachments`` exactly like the dims are. The client paints it into the
    reserved box instead of a grey rectangle while the preview loads."""
    auth = {"Authorization": "Bearer tok"}
    up = client.post(
        "/api/upload", headers=auth, files={"file": ("p.png", _png_bytes(), "image/png")}
    )
    key = up.json()["inbox_key"]
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "bht", "text": "pic", "attachments": [key]},
    )
    rows = client.get("/api/thread/bht", headers=auth).json()["messages"]
    msg = next(m for m in rows if m.get("attachments"))
    hashes = msg["attachment_blurhashes"]
    assert len(hashes) == len(msg["attachments"]) == 1
    assert isinstance(hashes[0], str) and len(hashes[0]) == 28


def test_legacy_photo_frame_heals_through_the_route(client):
    """End to end, through the route the phone actually calls: a row with no
    size and no blurhash on file comes back with both, and a portrait one comes
    back portrait rather than in the 4:3 box that squished it."""
    from paratrooper.web.thumbs import make_thumbnail

    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    portrait, pw, ph = make_thumbnail(_png_bytes(size=(480, 640)))
    store.add_thumbnail("old-tall.webp", portrait, ts="t")  # pre-columns row
    store.add_thumbnail("old-junk.webp", b"unreadable", ts="t")  # and a broken one
    store.add_message(ThreadEvent(
        thread_id="legacy", role="user", payload="two photos",
        attachments=["old-tall.webp", "old-junk.webp"], ts="2026-07-07T00:00:00+00:00",
    ))

    body = client.get("/api/thread/legacy", headers=auth)
    assert body.status_code == 200  # the broken row must not fail the read
    msg = body.json()["messages"][0]
    assert msg["attachment_dims"] == [[pw, ph], None]
    assert msg["attachment_dims"][0][1] > msg["attachment_dims"][0][0]  # portrait
    tall_hash, junk_hash = msg["attachment_blurhashes"]
    assert isinstance(tall_hash, str) and len(tall_hash) == 28
    assert junk_hash is None


def _history_frame(client, thread_id, seq, auth):
    """The one row history returns for a seq, the way the client pages it."""
    rows = client.get(
        f"/api/history/{thread_id}", headers=auth, params={"before": seq + 1, "limit": 1}
    ).json()["messages"]
    return next(m for m in rows if m["seq"] == seq)


def test_send_acks_with_the_history_frame(client):
    """THE contract the client leans on: the ACK is the finished frame, equal
    field for field to the one history hands back for that same seq. It lets
    the send path store the server's own row rather than invent one, so no
    second request is needed and the stored ts is the server clock. ``status``
    rides beside the frame and is the only key that is not part of it."""
    auth = {"Authorization": "Bearer tok"}
    up = client.post(
        "/api/upload", headers=auth, files={"file": ("p.png", _png_bytes(), "image/png")}
    )
    key = up.json()["inbox_key"]

    photo = client.post(
        "/api/send", headers=auth,
        json={"thread_id": "ackt", "text": "pic", "attachments": [key]},
    ).json()
    text = client.post(
        "/api/send", headers=auth, json={"thread_id": "ackt", "text": "words only"},
    ).json()

    for ack in (photo, text):
        assert ack["status"] == "buffered"  # the transport field stays put
        frame = {k: v for k, v in ack.items() if k != "status"}
        assert frame == _history_frame(client, "ackt", ack["seq"], auth)

    # and the photo ACK really carries the fields the client used to fetch back
    assert photo["attachment_dims"][0] is not None
    assert isinstance(photo["attachment_blurhashes"][0], str)
    # a text-only send stays lean: no attachment fields invented for it
    assert "attachment_dims" not in text and "attachment_blurhashes" not in text
    assert text["role"] == "user" and text["payload"] == "words only" and text["ts"]


def _named_socket(state, thread_id, name):
    """A connected stand-in that told the server which screen it is."""
    ws = _PresenceSocket()
    state.sockets.setdefault(thread_id, set()).add(ws)
    if name is not None:
        state.clients[ws] = name
    return ws


def test_a_send_reaches_every_other_screen_and_not_its_own(client):
    """Two screens, one conversation: the message goes to the other screen as the
    very frame the sender's answer carries, and never to the sender's own socket,
    whose answer already is that frame (a copy arriving first would race its
    optimistic bubble)."""
    auth = {"Authorization": "Bearer tok"}
    state = client.app.state.app_state
    mac = _named_socket(state, "two", "M")
    phone = _named_socket(state, "two", "P")
    ack = client.post(
        "/api/send", headers=auth,
        json={"thread_id": "two", "text": "from the mac", "client_id": "M"},
    ).json()
    frame = {k: v for k, v in ack.items() if k != "status"}
    assert phone.sent == [frame]
    assert mac.sent == []


def test_a_send_from_a_page_that_never_named_itself_reaches_the_screens_that_did(client):
    """A page cached from before this change sends no id. Its message still
    reaches every screen that named itself, and a socket that never named
    itself gets nothing new, so an old page behaves exactly as it did."""
    auth = {"Authorization": "Bearer tok"}
    state = client.app.state.app_state
    named = _named_socket(state, "two", "P")
    unnamed = _named_socket(state, "two", None)
    ack = client.post(
        "/api/send", headers=auth, json={"thread_id": "two", "text": "from an old page"},
    ).json()
    assert named.sent == [{k: v for k, v in ack.items() if k != "status"}]
    assert unnamed.sent == []


def test_the_echo_comes_before_the_job_marker(client):
    """Every screen sees the message, then its job marker. The echo is sent
    before the message is handed to the coordinator, so by the time the
    coordinator runs the frame is already on the other screen."""
    auth = {"Authorization": "Bearer tok"}
    state = client.app.state.app_state
    phone = _named_socket(state, "two", "P")
    seen_when_handled = []

    async def handle_message(thread_id, text, attachments):
        seen_when_handled.append(list(phone.sent))
        return "buffered"

    state.coordinator.handle_message = handle_message
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "two", "text": "first", "client_id": "M"},
    )
    [at_handling] = seen_when_handled
    assert [f["payload"] for f in at_handling] == ["first"]


def test_a_socket_names_itself_only_with_a_short_plain_id(client):
    """The id is a label, not a credential: one to 64 letters, digits and
    dashes. Anything else, or none, leaves the socket unnamed."""
    state = client.app.state.app_state
    queries = ["client=abc-123", "client=", f"client={'a' * 64}", f"client={'a' * 65}",
               "client=a%20b", "x=1"]
    with contextlib.ExitStack() as stack:
        for query in queries:
            stack.enter_context(
                client.websocket_connect(f"/ws?token=tok&thread=d&since=0&{query}")
            )
        assert _eventually(lambda: len(state.sockets.get("d", ())) == len(queries))
        assert sorted(state.clients.values()) == sorted(["abc-123", "a" * 64])


def test_thumb_route_serves_persisted_previews(client):
    auth = {"Authorization": "Bearer tok"}
    up = client.post(
        "/api/upload", headers=auth, files={"file": ("p.png", _png_bytes(), "image/png")}
    )
    key = up.json()["inbox_key"]

    # <img src> can't set headers, so the token rides the query string like /ws
    ok = client.get(f"/api/thumb/{key}", params={"token": "tok"})
    assert ok.status_code == 200 and ok.headers["content-type"] == "image/webp"

    assert client.get(f"/api/thumb/{key}").status_code == 401
    assert client.get(f"/api/thumb/{key}", params={"token": "wrong"}).status_code == 401
    assert client.get("/api/thumb/nope.png", params={"token": "tok"}).status_code == 404

    # a non-image upload never gets as far as a thumbnail now: it is refused at
    # the door (see the upload limits below), so nothing is stored to look up
    up2 = client.post(
        "/api/upload", headers=auth, files={"file": ("f.txt", b"plain text", "text/plain")}
    )
    assert up2.status_code == 415


# --- image contracts: each Docker image must import without the other's deps ---

def _import_in_subprocess(blocked_module: str, import_target: str) -> None:
    """Import ``import_target`` in a fresh interpreter with ``blocked_module``
    made unimportable (sys.modules[name] = None), simulating the Docker image
    where that dependency isn't installed."""
    import os
    import subprocess
    import sys

    code = (
        f"import sys; sys.modules[{blocked_module!r}] = None; "
        f"import {import_target}; print('ok')"
    )
    src = str((__import__('pathlib').Path(__file__).parent.parent / "src").resolve())
    env = {**os.environ, "PYTHONPATH": src}
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert proc.returncode == 0, f"{import_target} needs {blocked_module}:\n{proc.stderr[-1500:]}"


def test_web_app_imports_without_agent_sdk():
    """The web image installs .[web] only — importing the app must not pull the
    Agent SDK (this exact failure crash-looped the deployed web service)."""
    _import_in_subprocess("claude_agent_sdk", "paratrooper.web.app")


def test_worker_imports_without_fastapi():
    """The worker image installs .[agent] only — its entrypoint must not pull
    FastAPI (the mirror contract)."""
    _import_in_subprocess("fastapi", "paratrooper.web.worker_runner")


def test_connect_keeps_blocking_reads(monkeypatch):
    """redis-py 8 defaults socket_timeout to 5s, which kills BRPOP/pub-sub —
    connect() must pin it back to None (block forever)."""
    from paratrooper.web.queue import connect

    client = connect("redis://localhost:6399/0")  # lazy: no actual connection made
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["socket_timeout"] is None
    assert kwargs["socket_connect_timeout"] == 5.0


# --- render worker wake/sleep --------------------------------------------------

def test_render_control_from_env(monkeypatch):
    from paratrooper.web.render_control import RenderControl

    monkeypatch.delenv("RENDER_API_KEY", raising=False)
    monkeypatch.delenv("RENDER_WORKER_SERVICE_ID", raising=False)
    assert RenderControl.from_env() is None  # unset -> feature off
    monkeypatch.setenv("RENDER_API_KEY", "rnd_key")
    assert RenderControl.from_env() is None  # one of two -> still off
    monkeypatch.setenv("RENDER_WORKER_SERVICE_ID", "srv-abc123")
    rc = RenderControl.from_env()
    assert rc is not None and rc.worker_id == "srv-abc123"


def test_render_control_calls_api(monkeypatch):
    import httpx

    from paratrooper.web import render_control

    calls = []

    class _FakeClient:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None):
            calls.append((url, headers["Authorization"]))
            return httpx.Response(202, request=httpx.Request("POST", url))

    monkeypatch.setattr(render_control.httpx, "AsyncClient", _FakeClient)
    rc = render_control.RenderControl("rnd_key", "srv-abc123")
    assert _run(rc.resume_worker()) is True
    assert _run(rc.suspend_worker()) is True
    assert calls == [
        ("https://api.render.com/v1/services/srv-abc123/resume", "Bearer rnd_key"),
        ("https://api.render.com/v1/services/srv-abc123/suspend", "Bearer rnd_key"),
    ]


def test_render_control_resume_already_awake_is_success(monkeypatch, caplog):
    # Render refuses to resume a running service with a 400; that means the
    # worker is already awake — the desired state — so it must read as success
    # and stay out of the error log, not cry wolf on every warm wake
    import httpx

    from paratrooper.web import render_control

    def _client_returning(status, body):
        class _FakeClient:
            def __init__(self, timeout=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def post(self, url, headers=None):
                return httpx.Response(
                    status, text=body, request=httpx.Request("POST", url)
                )

        return _FakeClient

    rc = render_control.RenderControl("rnd_key", "srv-abc123")

    monkeypatch.setattr(
        render_control.httpx, "AsyncClient",
        _client_returning(400, '{"message":"only services suspended by a user can be resumed"}'),
    )
    with caplog.at_level("ERROR"):
        assert _run(rc.resume_worker()) is True
    assert not caplog.records

    # any other 400 is still a real failure and still logged loudly
    monkeypatch.setattr(
        render_control.httpx, "AsyncClient",
        _client_returning(400, '{"message":"service not found"}'),
    )
    assert _run(rc.resume_worker()) is False


def test_coordinator_has_pending():
    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        assert not coord.has_pending()
        await coord.handle_message("d", "add this", [])
        assert coord.has_pending()  # buffered
        await asyncio.sleep(0.05)
        assert coord.has_pending()  # running
        await coord.job_finished("d")
        assert not coord.has_pending()  # drained

    _run(scenario())


class _FakeRender:
    def __init__(self):
        self.suspended = 0
        self.resumed = 0

    async def suspend_worker(self):
        self.suspended += 1
        return True

    async def resume_worker(self):
        self.resumed += 1
        return True


class _FakeJobQueue:
    def __init__(self, pending=0):
        self.pending = pending
        self.polls = 0  # drain checks that got as far as asking the queue
        self.r = None  # the real lifespan hands this to RedisInbox; never used here

    async def pending_jobs(self):
        self.polls += 1
        return self.pending


def _linger_state(render, coord, queue, **kw):
    """AppState trimmed to what the worker-sleep machinery touches."""
    return AppState(config=example_config(), store=None, queue=queue, coordinator=coord,
                    inbox=None, render=render, **kw)


def test_maybe_suspend_only_when_drained():
    """A drain no longer suspends on the spot — it arms the linger countdown;
    non-drained states and render-off arm nothing (and never suspend)."""
    from paratrooper.web.app import _cancel_linger, _maybe_suspend_worker

    async def scenario():
        enq, intr, *_ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        render = _FakeRender()
        # nothing pending anywhere -> arms the countdown, no immediate suspend
        state = _linger_state(render, coord, _FakeJobQueue(0), linger_s=60)
        await _maybe_suspend_worker(state)
        assert state.linger_task is not None and render.suspended == 0
        _cancel_linger(state)  # don't leak the 60s timer out of the test
        # a job still queued -> no countdown
        state = _linger_state(render, coord, _FakeJobQueue(1), linger_s=60)
        await _maybe_suspend_worker(state)
        assert state.linger_task is None
        # a buffered batch -> no countdown
        await coord.handle_message("d", "more", [])
        state = _linger_state(render, coord, _FakeJobQueue(0), linger_s=60)
        await _maybe_suspend_worker(state)
        assert state.linger_task is None
        # render off -> no-op, no timers
        state = _linger_state(None, coord, _FakeJobQueue(0), linger_s=60)
        await _maybe_suspend_worker(state)
        assert state.linger_task is None and render.suspended == 0

    _run(scenario())


def test_linger_arms_on_drain_and_suspends_when_still_drained(monkeypatch):
    """Drain -> countdown; countdown firing with everything still drained ->
    suspend. Re-arming replaces the previous countdown (never stacks), and the
    linger length comes from PARATROOPER_WORKER_LINGER_S."""
    from paratrooper.web.app import DEFAULT_LINGER_S, _linger_seconds, _maybe_suspend_worker

    assert DEFAULT_LINGER_S == 300.0  # 5 min between turns without a cold boot
    monkeypatch.setenv("PARATROOPER_WORKER_LINGER_S", "0.02")

    async def scenario():
        enq, intr, *_ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        render = _FakeRender()
        state = _linger_state(render, coord, _FakeJobQueue(0))  # linger_s read from env
        assert state.linger_s == 0.02
        await _maybe_suspend_worker(state)
        assert state.linger_task is not None and render.suspended == 0
        await asyncio.sleep(0.06)
        assert render.suspended == 1  # fired still-drained -> napped
        # two drains back to back arm ONE countdown -> one more suspend, not two
        await _maybe_suspend_worker(state)
        await _maybe_suspend_worker(state)
        await asyncio.sleep(0.06)
        assert render.suspended == 2

    _run(scenario())
    monkeypatch.setenv("PARATROOPER_WORKER_LINGER_S", "soon")
    assert _linger_seconds() == DEFAULT_LINGER_S  # junk env value -> default, no crash


def test_activity_during_linger_cancels_suspend():
    """A message arriving mid-linger cancels the countdown (the send path:
    cancel, ingest, re-evaluate) — an active conversation never naps the
    worker, and nothing re-arms while its batch is pending."""
    from paratrooper.web.app import _cancel_linger, _maybe_suspend_worker

    async def scenario():
        enq, intr, *_ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        render = _FakeRender()
        state = _linger_state(render, coord, _FakeJobQueue(0), linger_s=0.05)
        await _maybe_suspend_worker(state)  # drained -> countdown armed
        assert state.linger_task is not None
        _cancel_linger(state)  # what /api/send does on any new message
        await coord.handle_message("d", "one more thing", [])
        await _maybe_suspend_worker(state)  # buffered batch -> must NOT re-arm
        assert state.linger_task is None
        await asyncio.sleep(0.1)  # well past the linger window
        assert render.suspended == 0

    _run(scenario())


def test_linger_fire_recheck_blocks_suspend_when_work_arrived():
    """Even an uncancelled countdown must not nap the worker if work showed up
    during the linger: the fire-time re-check covers both a buffered batch and
    a job already sitting in the queue."""
    from paratrooper.web.app import _maybe_suspend_worker

    async def scenario():
        enq, intr, *_ = _recorders()
        render = _FakeRender()
        # a message buffers into a long batch window while the countdown runs
        coord = ThreadCoordinator(enq, intr, window=60)
        state = _linger_state(render, coord, _FakeJobQueue(0), linger_s=0.02)
        await _maybe_suspend_worker(state)
        await coord.handle_message("d", "surprise", [])  # nothing cancels the countdown
        await asyncio.sleep(0.06)
        assert render.suspended == 0  # re-check saw the buffer
        # a job lands in the queue while the countdown runs
        idle_coord = ThreadCoordinator(enq, intr, window=60)
        state = _linger_state(render, idle_coord, _FakeJobQueue(0), linger_s=0.02)
        await _maybe_suspend_worker(state)
        state.queue.pending = 1
        await asyncio.sleep(0.06)
        assert render.suspended == 0  # re-check saw the queued job

    _run(scenario())


def test_send_route_resets_linger(client):
    """The wiring: /api/send cancels a pending countdown and re-arms only when
    the message leaves everything drained (_FakeCoordinator holds nothing, so
    each send ends drained -> a fresh countdown replaces the old one)."""
    state = client.app.state.app_state
    render = _FakeRender()
    state.render, state.queue, state.linger_s = render, _FakeJobQueue(0), 9999.0
    auth = {"Authorization": "Bearer tok"}
    client.post("/api/send", headers=auth, json={"thread_id": "d", "text": "hi"})
    first = state.linger_task
    assert first is not None and not first.done()
    client.post("/api/send", headers=auth, json={"thread_id": "d", "text": "again"})
    assert state.linger_task is not first  # replaced, never stacked
    assert render.suspended == 0  # long linger: nothing fired during the test


def _booted_app(tmp_path, monkeypatch, render, queue):
    """The app on its REAL lifespan (no injected state) — the boot the deployed
    service takes, with Key Value, the render control and the result relay
    faked. A long linger keeps every countdown it arms from ever firing."""
    import paratrooper.web.app as app_mod

    class Control:  # RenderControl.from_env(): the cost saver is configured
        @staticmethod
        def from_env():
            return render

    async def no_relay(_state):  # the real relay wants a pub/sub client
        return None

    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "tok")
    monkeypatch.setenv("PARATROOPER_WORKER_LINGER_S", "9999")
    monkeypatch.setattr(app_mod, "load_config", lambda: _config(tmp_path))
    monkeypatch.setattr(app_mod, "connect", lambda: None)
    monkeypatch.setattr(app_mod, "JobQueue", lambda _client: queue)
    monkeypatch.setattr(app_mod, "RenderControl", Control)
    monkeypatch.setattr(app_mod, "_result_relay", no_relay)
    return create_app()


def test_start_up_arms_the_countdown_a_redeploy_killed(tmp_path, monkeypatch):
    """The redeploy gap: a countdown lives only in the memory of the process
    that armed it, so a fresh one re-runs the drain check itself — once, with
    the queue client and the render control already on the state — and arms its
    own countdown over the same interval, instead of waiting for a message that
    may never come."""
    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        assert queue.polls == 1  # the check ran, and ran once
        # and it ran late enough to reach both: nothing else could have armed it
        assert state.render is render and state.queue is queue
        assert state.linger_task is not None and not state.linger_task.done()
        assert state.linger_s == 9999.0  # PARATROOPER_WORKER_LINGER_S, as anywhere else
        assert render.suspended == 0  # boot arms the countdown, it never suspends
    assert state.linger_task is None  # and shutdown drops it again


def test_start_up_leaves_a_busy_worker_alone(tmp_path, monkeypatch):
    """Work still in the queue at boot means the worker is needed: arm nothing,
    exactly as any other drain check would, and let the end of that turn do it."""
    render, queue = _FakeRender(), _FakeJobQueue(1)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        assert queue.polls == 1 and state.linger_task is None
        assert render.suspended == 0
        assert c.get("/api/health").json()["ok"] is True


def test_start_up_survives_a_failing_drain_check(tmp_path, monkeypatch):
    """A Key Value that won't answer the check costs a nap, never the boot:
    the failure is swallowed and the service comes up serving."""
    render, queue = _FakeRender(), _FakeJobQueue(0)
    asked = []

    async def unreachable():
        asked.append(1)
        raise RuntimeError("key value unreachable")

    queue.pending_jobs = unreachable
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        assert asked == [1]  # the check ran, and its failure went no further
        assert state.linger_task is None  # a check that failed arms nothing
        assert c.get("/api/health").json()["ok"] is True


_CHAT_URL = "/ws?token=tok&thread=d&since=0"


def test_looking_at_the_chat_wakes_the_worker_at_most_once_a_minute(tmp_path, monkeypatch):
    """A look at the chat (the screen's first "on screen now") is where the
    sleeping worker is woken: its cold start then runs while the owner reads and
    types. One Render call a minute however often a screen looks, and Render's
    own health check never wakes anything."""
    import time

    import paratrooper.web.app as app_mod
    from paratrooper.web.app import PRESENCE_PING

    now = [1000.0]
    monkeypatch.setattr(app_mod, "_clock", lambda: now[0])
    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        booted = state.linger_task  # the countdown boot armed for an idle worker
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: render.resumed == 1)
            # the look re-armed the countdown, so an open that never sends still
            # lets the worker sleep
            assert _eventually(lambda: state.linger_task is not booted)
            assert state.linger_task is not None and not state.linger_task.done()
        for later in (1000.0, 1059.0):  # inside the minute: nothing more
            now[0] = later
            with c.websocket_connect(_CHAT_URL) as sock:
                sock.send_text(PRESENCE_PING)
                time.sleep(0.2)
            assert render.resumed == 1
        now[0] = 1061.0  # past it: the worker is woken again
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: render.resumed == 2)
        for _ in range(3):  # Render's health check wakes nothing
            assert c.get("/api/health").json()["ok"] is True
        time.sleep(0.2)
        assert render.resumed == 2


def test_a_refused_socket_wakes_nothing(tmp_path, monkeypatch):
    """The wake sits after the token check, so a caller who is not signed in
    cannot be what keeps the worker awake."""
    import time

    from starlette.websockets import WebSocketDisconnect

    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        with pytest.raises(WebSocketDisconnect) as refused:
            with c.websocket_connect("/ws?token=wrong&thread=d&since=0") as sock:
                sock.receive_json()
        assert refused.value.code == 4401
        time.sleep(0.2)
        assert render.resumed == 0
        assert c.app.state.app_state.wake_task is None


def test_a_look_with_work_still_queued_wakes_the_worker_but_arms_no_countdown(
    tmp_path, monkeypatch
):
    """A job waiting in the list is what the worker is for: the look resumes it,
    and the countdown to suspend stays unarmed until that work has drained."""
    from paratrooper.web.app import PRESENCE_PING

    render, queue = _FakeRender(), _FakeJobQueue(1)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        assert state.linger_task is None  # boot saw pending work and armed nothing
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: render.resumed == 1)
            assert _eventually(lambda: queue.polls >= 2)  # the look asked the drain check too
            assert state.linger_task is None


def test_a_look_without_render_control_has_nothing_to_wake(client):
    """Without the cost saver the worker runs always-on: a look arms no
    countdown and starts no resume call."""
    from paratrooper.web.app import PRESENCE_PING

    state = client.app.state.app_state
    assert state.render is None
    with client.websocket_connect(_CHAT_URL) as sock:
        sock.send_text(PRESENCE_PING)
        assert _eventually(lambda: len(state.presence) == 1)
    assert state.linger_task is None
    assert state.wake_task is None


def test_a_socket_that_never_looks_wakes_nothing(tmp_path, monkeypatch):
    """A socket is not a reader: the Mac app holds one open with its window
    closed and reopens one after every sleep. Opening one, and the keep and
    away bytes, wake nothing."""
    import time

    from paratrooper.web.app import PRESENCE_AWAY, PRESENCE_KEEP

    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text(PRESENCE_KEEP)
            sock.send_text(PRESENCE_AWAY)
            time.sleep(0.3)
        assert render.resumed == 0
        assert c.app.state.app_state.wake_task is None


def test_coming_back_to_the_chat_wakes_the_worker_again(tmp_path, monkeypatch):
    """The first look after an "away" counts as a new look; a second look with
    no away between is the same look and wakes nothing more."""
    import time

    import paratrooper.web.app as app_mod
    from paratrooper.web.app import PRESENCE_AWAY, PRESENCE_PING

    now = [1000.0]
    monkeypatch.setattr(app_mod, "_clock", lambda: now[0])
    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: render.resumed == 1)
            sock.send_text(PRESENCE_AWAY)
            assert _eventually(lambda: all(r.away for r in state.presence.values()))
            now[0] = 1061.0
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: render.resumed == 2)
            now[0] = 1200.0
            sock.send_text(PRESENCE_PING)  # no away between: the same look
            time.sleep(0.3)
            assert render.resumed == 2


def test_a_mac_look_wakes_nothing_and_its_typing_wakes_at_most_once_a_minute(
    tmp_path, monkeypatch
):
    """The Mac page says it is looking with its own frame, which records the
    presence the push rules read and wakes nothing; starting to type is what
    wakes the worker, on the same once-a-minute throttle as a look."""
    import time

    import paratrooper.web.app as app_mod
    from paratrooper.web.app import PRESENCE_LOOK, PRESENCE_TYPING

    now = [1000.0]
    monkeypatch.setattr(app_mod, "_clock", lambda: now[0])
    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        state = c.app.state.app_state
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text(PRESENCE_LOOK)
            assert _eventually(lambda: len(state.presence) == 1)
            [record] = list(state.presence.values())
            assert record.away is False  # still a look, for the push rules
            sock.send_text(PRESENCE_LOOK)
            time.sleep(0.2)
            assert render.resumed == 0 and state.wake_task is None
            sock.send_text(PRESENCE_TYPING)
            assert _eventually(lambda: render.resumed == 1)
            now[0] = 1059.0  # inside the minute: nothing more
            sock.send_text(PRESENCE_TYPING)
            time.sleep(0.2)
            assert render.resumed == 1
            now[0] = 1061.0
            sock.send_text(PRESENCE_TYPING)
            assert _eventually(lambda: render.resumed == 2)


def test_a_phone_look_still_wakes_and_an_unknown_frame_still_changes_nothing(
    tmp_path, monkeypatch
):
    """The phone, and a page cached from before the Mac frames existed, send
    the ping and wake the worker exactly as before; a frame this server has
    never heard of is ignored, which is what an older server does with ours."""
    import time

    import paratrooper.web.app as app_mod
    from paratrooper.web.app import PRESENCE_PING

    monkeypatch.setattr(app_mod, "_clock", lambda: 1000.0)
    render, queue = _FakeRender(), _FakeJobQueue(0)
    with TestClient(_booted_app(tmp_path, monkeypatch, render, queue)) as c:
        with c.websocket_connect(_CHAT_URL) as sock:
            sock.send_text("z")
            time.sleep(0.2)
            assert render.resumed == 0
            sock.send_text(PRESENCE_PING)
            assert _eventually(lambda: render.resumed == 1)


def test_a_job_wakes_the_worker_without_any_typing_signal(tmp_path):
    """Sending reaches the worker through the job it enqueues, and that resumes
    the worker on its own, so a Mac that never sent the typing signal (pasted
    text, a retry from the outbox) still gets its reply."""
    from paratrooper.web.app import _enqueue_job

    render = _FakeRender()
    state = AppState(
        config=example_config(), store=ThreadStore(tmp_path / "t.sqlite"),
        queue=_FakeJobQueue(0), coordinator=_FakeCoordinator(),
        inbox=DiskInbox(tmp_path / "ib"), render=render,
    )
    state.queue.enqueue = _async_noop
    _run(_enqueue_job(state, "d", "job-1", "hello", []))
    assert render.resumed == 1


async def _async_noop(*_args):
    return None


def test_the_keep_byte_moves_no_presence(client):
    """The keep byte keeps a socket honest and says nothing about where the
    reader is: alone it records nothing, and after a ping it changes neither the
    stamp nor the flag."""
    from paratrooper.web.app import PRESENCE_KEEP, PRESENCE_PING

    state = client.app.state.app_state
    with client.websocket_connect(_CHAT_URL) as sock:
        sock.send_text(PRESENCE_KEEP)
        sock.send_text(PRESENCE_PING)
        assert _eventually(lambda: len(state.presence) == 1)
        [record] = list(state.presence.values())
        seen, away = record.seen, record.away
        sock.send_text(PRESENCE_KEEP)
        sock.send_text("stray")  # frames are read in order: this one landing proves the k did
        sock.send_text(PRESENCE_KEEP)
        assert (record.seen, record.away) == (seen, away)


def test_worker_traffic_drops_a_countdown_armed_blind():
    """The one countdown the drain check can get wrong: a turn the worker picked
    up before this process started is invisible to it (the coordinator's memory
    of that turn died with the old process, and the queue counts only unclaimed
    work), so boot can arm a countdown mid-turn. The worker's next word says
    otherwise and drops it; the turn's own terminal arms the next one."""
    from paratrooper.web.app import _maybe_suspend_worker, _relay_result
    from paratrooper.web.models import ResultMessage

    async def scenario():
        enq, intr, *_ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02)
        render = _FakeRender()
        state = _linger_state(render, coord, _FakeJobQueue(0), linger_s=0.05)
        await _maybe_suspend_worker(state)  # boot: nothing visible -> armed
        assert state.linger_task is not None
        await _relay_result(state, "d", ResultMessage(job_id="j1", kind="typing"))
        assert state.linger_task is None
        await asyncio.sleep(0.1)  # well past the linger window
        assert render.suspended == 0  # the working worker was left alone

    _run(scenario())


def test_push_routes(client, monkeypatch):
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    auth = {"Authorization": "Bearer tok"}
    assert client.get("/api/push/key", headers=auth).json() == {"key": None}  # not configured
    sub = {"endpoint": "https://web.push.apple.com/xyz", "keys": {"p256dh": "k", "auth": "a"}}
    assert client.post("/api/push/subscribe", headers=auth, json=sub).json() == {"ok": True}
    assert client.app.state.app_state.store.subscriptions() == [sub]
    assert client.post("/api/push/subscribe", headers=auth, json={}).status_code == 400


# a real browser push address: registration now refuses anything else
def _sub(name):
    return {
        "endpoint": f"https://web.push.apple.com/{name}",
        "keys": {"p256dh": "k", "auth": "a"},
    }


def test_subscribing_with_replaces_drops_the_rotated_away_row(client, caplog):
    """The whole point: a phone that rotated its address while the app was
    closed leaves ONE row, not two. Two rows meant two sends per result — and
    the stale one is not visibly dead, because Apple answers 201 for it and
    shows nothing."""
    import logging

    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    old = _sub("old-address")
    client.post("/api/push/subscribe", headers=auth, json=old)
    assert store.subscriptions() == [old]

    new = _sub("new-address")
    with caplog.at_level(logging.INFO, logger="paratrooper.web.app"):
        response = client.post(
            "/api/push/subscribe", headers=auth, json={**new, "replaces": old["endpoint"]}
        )
    assert response.json() == {"ok": True}
    # one row, the new address, and "replaces" stored nowhere — it is transport
    assert store.subscriptions() == [new]

    from paratrooper.web import push

    assert any(
        "replaces" in r.message
        and push.endpoint_fingerprint(new["endpoint"]) in r.message
        and push.endpoint_fingerprint(old["endpoint"]) in r.message
        for r in caplog.records
    )
    assert "old-address" not in caplog.text and "new-address" not in caplog.text


def test_re_registering_the_same_address_never_duplicates_or_deletes_itself(client):
    """The page re-registers on every open. An unchanged address must upsert the
    one row — and naming itself in `replaces` must not delete the row that same
    request just wrote."""
    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    sub = _sub("steady-address")
    for _ in range(3):
        client.post("/api/push/subscribe", headers=auth, json=sub)
    assert store.subscriptions() == [sub]

    client.post("/api/push/subscribe", headers=auth, json={**sub, "replaces": sub["endpoint"]})
    assert store.subscriptions() == [sub]

    # a device the server has never heard of is still just an add
    client.post("/api/push/subscribe", headers=auth, json={**_sub("other"), "replaces": None})
    assert len(store.subscriptions()) == 2


def test_replaces_naming_an_unknown_address_is_a_harmless_no_op(client):
    """A page whose memo is older than the server's row (the second rotation in
    a row, a restored backup) must not fail the registration it came with."""
    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    sub = _sub("current")
    response = client.post(
        "/api/push/subscribe",
        headers=auth,
        json={**sub, "replaces": "https://web.push.apple.com/never-registered"},
    )
    assert response.json() == {"ok": True}
    assert store.subscriptions() == [sub]


# --- only a browser push service may be registered ----------------------------

def test_only_browser_push_services_may_be_registered(client):
    """A registered endpoint is an address this service POSTs its own text to,
    over and over. Anything a browser did not mint is refused."""
    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    for endpoint in (
        "https://attacker.example/collect",
        "http://web.push.apple.com/plain-http",  # https only
        "https://evil.example/web.push.apple.com/looks-right",  # host, not letters
        "https://web.push.apple.com.evil.example/suffix",
        "not a url at all",
    ):
        refused = client.post(
            "/api/push/subscribe", headers=auth,
            json={"endpoint": endpoint, "keys": {"p256dh": "k", "auth": "a"}},
        )
        assert refused.status_code == 400, endpoint
        assert refused.json()["detail"] == "that is not a browser notification address"
    assert store.subscriptions() == []

    # and every service the app can actually be installed on is accepted
    from paratrooper.web import push

    for host in push.PUSH_SERVICE_HOSTS:
        ok = client.post(
            "/api/push/subscribe", headers=auth,
            json={"endpoint": f"https://{host}/device", "keys": {"p256dh": "k", "auth": "a"}},
        )
        assert ok.status_code == 200, host
    assert len(store.subscriptions()) == len(push.PUSH_SERVICE_HOSTS)


def test_replaces_cannot_name_an_address_a_browser_never_minted(client):
    """"replaces" deletes a row by name, so an unchecked one let a single
    request unregister the phone. The registration it rode in on goes too."""
    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    real = _sub("the-phone")
    client.post("/api/push/subscribe", headers=auth, json=real)

    refused = client.post(
        "/api/push/subscribe", headers=auth,
        json={**_sub("attacker"), "replaces": "https://attacker.example/collect"},
    )
    assert refused.status_code == 400
    assert store.subscriptions() == [real]  # the phone is still registered


# --- a rotated sign-in token takes every registration with it -----------------

def test_a_changed_sign_in_token_drops_every_registration(tmp_path, monkeypatch):
    """Rotating the token is how a device is taken off the app. A registration
    that outlives the rotation is a push going to a phone that is signed out."""
    from paratrooper.web import push
    from paratrooper.web.app import drop_subscriptions_on_token_change

    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "first-token")
    store = ThreadStore(tmp_path / "t.sqlite")
    store.add_subscription("https://web.push.apple.com/a", '{"endpoint": "a"}')
    store.add_subscription("https://web.push.apple.com/b", '{"endpoint": "b"}')

    # a database that has never held a fingerprint counts as changed: the rows
    # on it were registered under a token nothing here can vouch for
    assert drop_subscriptions_on_token_change(store) == 2
    assert store.subscriptions() == []
    assert store.setting(push.TOKEN_SETTING) == push.token_fingerprint("first-token")

    # the same token again is a no-op, so a redeploy costs nobody their setup
    store.add_subscription("https://web.push.apple.com/c", '{"endpoint": "c"}')
    assert drop_subscriptions_on_token_change(store) == 0
    assert len(store.subscriptions()) == 1

    # and the rotation itself
    monkeypatch.setenv("PARATROOPER_APP_TOKEN", "second-token")
    assert drop_subscriptions_on_token_change(store) == 1
    assert store.subscriptions() == []
    assert store.setting(push.TOKEN_SETTING) == push.token_fingerprint("second-token")
    # the token itself is never what is written down
    assert "second-token" not in (store.setting(push.TOKEN_SETTING) or "")


def test_the_token_fingerprint_check_survives_a_missing_token(tmp_path, monkeypatch):
    """The service cannot serve a route without a token, and this is not the
    place that says so: it leaves the rows alone and lets the boot continue."""
    from paratrooper.web.app import drop_subscriptions_on_token_change

    monkeypatch.delenv("PARATROOPER_APP_TOKEN", raising=False)
    store = ThreadStore(tmp_path / "t.sqlite")
    store.add_subscription("https://web.push.apple.com/a", '{"endpoint": "a"}')
    assert drop_subscriptions_on_token_change(store) == 0
    assert len(store.subscriptions()) == 1


# --- log out unregisters this device ------------------------------------------

def test_logging_out_unregisters_the_device(client):
    auth = {"Authorization": "Bearer tok"}
    store = client.app.state.app_state.store
    mine, other = _sub("this-phone"), _sub("some-other-device")
    for sub in (mine, other):
        client.post("/api/push/subscribe", headers=auth, json=sub)

    gone = client.post(
        "/api/push/unsubscribe", headers=auth, json={"endpoint": mine["endpoint"]}
    )
    assert gone.json() == {"ok": True}
    assert store.subscriptions() == [other]

    # idempotent: a log out must always finish, even a second one
    assert client.post(
        "/api/push/unsubscribe", headers=auth, json={"endpoint": mine["endpoint"]}
    ).status_code == 200
    # and it is the same gate and the same address check as registration
    assert client.post(
        "/api/push/unsubscribe", json={"endpoint": mine["endpoint"]}
    ).status_code == 401
    assert client.post(
        "/api/push/unsubscribe", headers=auth, json={"endpoint": "https://attacker.example/x"}
    ).status_code == 400
    assert store.subscriptions() == [other]


def test_watchdog_clears_stuck_job():
    """A job whose done/error never arrived must not block the thread forever."""
    async def scenario():
        enq, intr, enqueued, _ = _recorders()
        coord = ThreadCoordinator(enq, intr, window=0.02, job_deadline=0.05)
        await coord.handle_message("d", "first", [])
        await asyncio.sleep(0.05)  # fires -> running
        assert len(enqueued) == 1 and coord.has_pending()
        await asyncio.sleep(0.06)  # deadline passes, no done ever arrives
        await coord.handle_message("d", "second", [])  # watchdog unblocks
        await asyncio.sleep(0.05)
        assert [e["text"] for e in enqueued] == ["first", "second"]

    _run(scenario())


def test_unprocessed_user_messages(tmp_path):
    """Messages after the last job marker are the ones a restart swallowed."""
    store = ThreadStore(tmp_path / "t.sqlite")

    def add(role, payload, kind=None, thread="d"):
        return store.add_message(ThreadEvent(
            thread_id=thread, role=role, payload=payload, ts="2026-07-06T00:00:00Z", kind=kind,
        ))

    add("user", "covered msg")
    add("system", "job-abc", kind="job")  # marker: everything above is covered
    add("agent", "reply", kind="done")
    add("user", "swallowed one")
    add("user", "swallowed two")
    add("user", "other thread msg", thread="e")  # no marker in e at all
    got = store.unprocessed_user_messages()
    assert [(t, m.payload) for t, m in got] == [
        ("d", "swallowed one"), ("d", "swallowed two"), ("e", "other thread msg"),
    ]


def test_recover_unprocessed_feeds_coordinator(tmp_path):
    from paratrooper.web.app import recover_unprocessed

    store = ThreadStore(tmp_path / "t.sqlite")
    store.add_message(ThreadEvent(
        thread_id="d", role="user", payload="lost msg", ts="2026-07-06T00:00:00Z",
    ))
    coord = _FakeCoordinator()
    state = AppState(
        config=example_config(), store=store, queue=object(), coordinator=coord,
        inbox=DiskInbox(tmp_path / "ib"),
    )

    async def scenario():
        n = await recover_unprocessed(state)
        assert n == 1
        assert coord.calls == [("d", "lost msg", [])]

    _run(scenario())


def test_failed_job_reports_error_and_spares_the_loop(tmp_path):
    """The production incident: an expired attachment raised KeyError, which
    killed the whole worker and silently ate the queue. A failing job must
    publish a visible error and leave the loop alive."""
    from paratrooper.web.models import JobMessage
    from paratrooper.web.worker_runner import Worker

    published = []

    class _FakeQueue:
        def __init__(self):
            self.r = _FakeRedis()  # empty store -> attachment lookup misses

        async def publish_result(self, thread_id, result):
            published.append(result)


    cfg = pinboard_config(tmp_path)
    w = Worker(_FakeQueue(), config=cfg)
    msg = JobMessage(job_id="j1", thread_id="d", text="add this",
                     attachments=[_aged_key(30 * 3600)])  # really is past the TTL

    _run(w._run_one(msg))  # must NOT raise

    kinds = [r.kind for r in published]
    assert kinds[0] == "working"
    assert "error" in kinds
    err = next(r for r in published if r.kind == "error")
    assert "older than 24 hours" in str(err.payload)


def test_shutdown_requeues_job_without_user_facing_noise(tmp_path, monkeypatch):
    """A deploy SIGTERM killed a job mid-screenshot and blocked its thread for
    11 hours. On shutdown-cancel the job must be requeued whole: no 'interrupted'
    error published, staged attachments kept for the re-run."""
    from paratrooper.web.models import JobMessage
    from paratrooper.web.worker_runner import Worker

    published, requeued = [], []

    class _FakeQueue:
        def __init__(self):
            self.r = _FakeRedis()

        async def publish_result(self, thread_id, result):
            published.append(result)

        async def requeue_front(self, job):
            requeued.append(job.job_id)


    cfg = pinboard_config(tmp_path)
    q = _FakeQueue()
    w = Worker(q, config=cfg)
    # stage an attachment so we can assert it survives a shutdown-cancel
    _run(w.inbox.put("k.jpeg", b"img"))
    msg = JobMessage(job_id="j1", thread_id="d", text="add", attachments=["k.jpeg"])

    # pin the job in-flight so the cancel deterministically lands mid-run
    import paratrooper.web.worker_runner as wr

    async def slow_run_job(*a, **kw):
        await asyncio.sleep(30)

    monkeypatch.setattr(wr, "run_job", slow_run_job)

    async def scenario():
        w._shutting_down = True  # simulate SIGTERM arriving
        task = asyncio.ensure_future(w._run_one(msg))
        await asyncio.sleep(0.05)  # let it reach run_job and park there
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    _run(scenario())
    kinds = [r.kind for r in published]
    assert "error" not in kinds  # no fake 'interrupted' bubble on deploys
    assert _run(w.inbox.get("k.jpeg")) == b"img"  # attachment kept for the re-run


class _RecordingQueue:
    """Worker-side fake: the shared store plus a log of what reached the phone."""

    def __init__(self):
        self.r = _FakeRedis()
        self.published: list = []
        self.requeued: list = []

    async def publish_result(self, thread_id, result):
        self.published.append(result)

    async def requeue_front(self, job):
        self.requeued.append(job.job_id)


def _worker(tmp_path):
    from paratrooper.web.worker_runner import Worker

    return Worker(_RecordingQueue(), config=pinboard_config(tmp_path))


def _scratch_exists(tmp_path, key) -> bool:
    """Is the worker's own materialized copy on its local disk right now?"""
    return (tmp_path / "inbox" / key).exists()


def test_superseded_run_leaves_the_photo_there_for_the_rerun(tmp_path, monkeypatch):
    """The incident: he sent photos, then sent another message while the run was
    still going. That send supersedes the run (batching folds the running batch
    back in front of the buffer, so the rerun carries the SAME keys) and then
    cancels it. The dying run's teardown deleted the shared copy, and the rerun
    found nothing. A job only reads that copy, so a cancelled job must leave it
    exactly where it found it."""
    import paratrooper.web.worker_runner as wr
    from paratrooper.web.models import JobMessage

    w = _worker(tmp_path)
    key = new_key("photo.jpeg")
    _run(w.inbox.put(key, b"pixels"))
    seen, park = [], [True]

    async def fake_run_job(job, **kw):
        seen.append(list(job.attachments))
        if park[0]:
            await asyncio.sleep(30)  # pin it in flight so the cancel lands mid-run

    monkeypatch.setattr(wr, "run_job", fake_run_job)

    async def scenario():
        first = JobMessage(job_id="j1", thread_id="d", text="these two",
                           attachments=[key])
        task = asyncio.ensure_future(w._run_one(first))
        await asyncio.sleep(0.05)
        task.cancel()  # exactly what the interrupt listener does on a supersede
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not _scratch_exists(tmp_path, key)  # its own copy IS gone
        assert await w.inbox.get(key) == b"pixels"  # the shared one is untouched

        park[0] = False  # the rerun the coordinator fires next, same key
        rerun = JobMessage(job_id="j2", thread_id="d", text="these two\nand this",
                           attachments=[key])
        await w._run_one(rerun)

    _run(scenario())
    assert seen == [[key], [key]]  # the rerun really did get the photo
    # the cancel itself is the only error, and the web swallows that one for a
    # superseded run: nothing about a lost photo ever reaches him
    assert [str(r.payload) for r in w.queue.published if r.kind == "error"] == ["interrupted"]


def test_local_scratch_copy_is_cleaned_up_on_every_path(tmp_path, monkeypatch):
    """The copy a job materializes on its own disk is the one thing it does own,
    so it goes on the way out of every path: finished, failed, interrupted, and
    deploy shutdown. The shared copy goes on none of them, which is why the
    teardown needs no special cases any more."""
    import paratrooper.web.worker_runner as wr
    from paratrooper.web.models import JobMessage

    w = _worker(tmp_path)
    outcome = ["ok"]

    async def fake_run_job(job, **kw):
        # the scratch copy must be sitting there while the job is running
        assert _scratch_exists(tmp_path, job.attachments[0])
        if outcome[0] == "boom":
            raise RuntimeError("agent blew up")
        if outcome[0] == "hang":
            await asyncio.sleep(30)

    monkeypatch.setattr(wr, "run_job", fake_run_job)

    def one_run(name, *, cancel=False, shutting_down=False):
        key = new_key(f"{name}.jpeg")
        _run(w.inbox.put(key, b"pixels"))
        msg = JobMessage(job_id=name, thread_id="d", text=name, attachments=[key])

        async def scenario():
            w._shutting_down = shutting_down
            if not cancel:
                await w._run_one(msg)
                return
            task = asyncio.ensure_future(w._run_one(msg))
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        _run(scenario())
        w._shutting_down = False
        assert not _scratch_exists(tmp_path, key), f"{name}: scratch copy left behind"
        assert _run(w.inbox.get(key)) == b"pixels", f"{name}: shared copy deleted"

    one_run("finished")
    outcome[0] = "boom"
    one_run("failed")
    outcome[0] = "hang"
    one_run("interrupted", cancel=True)
    one_run("shutdown", cancel=True, shutting_down=True)


# words from inside the machine that must never reach a chat bubble
_INTERNAL_WORDS = ("staging", "stage", "inbox", "blob", "key", "ttl", "redis", "store")


def test_missing_photo_message_never_claims_a_cause_it_did_not_check():
    """The old line said photos "expired from staging" whatever had happened,
    and it once said that 93ms after he sent them. The TTL runs from the upload and
    the key carries the upload second, so running out of time is checkable.
    Claim it only when it checks out, and say it in words he'd use."""
    from paratrooper.web.worker_runner import _missing_photos_message

    day = 24 * 3600
    ran_out = _missing_photos_message([_aged_key(day + 3600)], day)
    assert ran_out == (
        "That photo is older than 24 hours, and I only keep photos for that long. "
        "Please send it again."
    )
    # sent minutes ago and already gone: something else happened, so say only
    # what is known. Never the word expired, never a duration.
    fresh = _missing_photos_message([_aged_key(120)], day)
    assert fresh == (
        "I couldn't find that photo when I went to open it. Please send it again."
    )
    assert "expire" not in fresh and "24 hours" not in fresh and "older" not in fresh
    # a key with no readable upload time is unknown, not old
    assert _missing_photos_message(["deadbeef" * 4 + ".jpeg"], day) == fresh
    # one of them recent is enough to drop the claim for all of them
    mixed = _missing_photos_message([_aged_key(day + 3600), _aged_key(60)], day)
    assert "24 hours" not in mixed and "them again" in mixed
    both_old = _missing_photos_message([_aged_key(day + 60), _aged_key(day + 90)], day)
    assert both_old.startswith("Those photos are older than 24 hours")

    for message in (ran_out, fresh, mixed, both_old):
        low = message.lower()
        assert not any(w in low for w in _INTERNAL_WORDS), message


def test_missing_photo_reaches_the_phone_in_plain_words(tmp_path, monkeypatch):
    """End to end: a photo genuinely past its day, and one that just isn't
    there, both land as an error bubble that reads like a person wrote it."""
    import paratrooper.web.worker_runner as wr
    from paratrooper.web.models import JobMessage

    async def never(*a, **kw):
        raise AssertionError("the job must not run with photos it couldn't read")

    monkeypatch.setattr(wr, "run_job", never)
    w = _worker(tmp_path)

    _run(w._run_one(JobMessage(job_id="j1", thread_id="d", text="look",
                               attachments=[_aged_key(30 * 3600)])))
    _run(w._run_one(JobMessage(job_id="j2", thread_id="d", text="look",
                               attachments=[new_key("photo.jpeg")])))

    old_err, new_err = (str(r.payload) for r in w.queue.published if r.kind == "error")
    assert "older than 24 hours" in old_err
    assert "older" not in new_err and "expire" not in new_err
    for message in (old_err, new_err):
        assert not any(word in message.lower() for word in _INTERNAL_WORDS), message


def test_requeue_front_puts_job_next_in_line():
    from paratrooper.web.models import JobMessage
    from paratrooper.web.queue import JobQueue

    calls = []

    class _R:
        async def rpush(self, key, val):
            calls.append(("rpush", key))

    q = JobQueue(_R())
    _run(q.requeue_front(JobMessage(job_id="j", thread_id="d", text="x")))
    assert calls == [("rpush", "paratrooper:jobs")]  # consumption end of the list


def test_publish_maps_error_to_409_with_detail(client, monkeypatch):
    """A failed merge must tell the phone WHY (409 + detail), not 500."""
    import paratrooper.web.app as app_mod
    from paratrooper.web.publish import PublishError

    monkeypatch.setenv("PARATROOPER_GITHUB_TOKEN", "tok")

    def boom(*a, **kw):
        raise PublishError("merge failed (405): Pull Request is not mergeable")

    monkeypatch.setattr(
        app_mod, "get_pull_request", lambda *a, **kw: _pr(full_name="AsteroidHunter/webpage")
    )
    monkeypatch.setattr(app_mod, "merge_pull_request", boom)
    auth = {"Authorization": "Bearer tok"}
    r = client.post("/api/publish", headers=auth,
                    json={"thread_id": "d", "pr": "https://github.com/o/r/pull/3"})
    assert r.status_code == 409
    assert "not mergeable" in r.json()["detail"]


def test_publish_success_persists_confirmation(client, monkeypatch):
    import paratrooper.web.app as app_mod

    monkeypatch.setenv("PARATROOPER_GITHUB_TOKEN", "tok")
    monkeypatch.setattr(
        app_mod, "get_pull_request",
        lambda *a, **kw: _pr(full_name="AsteroidHunter/webpage", sha="c0ffee"),
    )
    merged: dict = {}

    def record(*a, **kw):
        merged.update(kw)
        return {"sha": "abc123"}

    monkeypatch.setattr(app_mod, "merge_pull_request", record)
    auth = {"Authorization": "Bearer tok"}
    r = client.post("/api/publish", headers=auth,
                    json={"thread_id": "d", "pr": "7"})
    assert r.json() == {"merged": True, "sha": "abc123"}
    assert merged["sha"] == "c0ffee"  # the merge was pinned to the read-back head
    rows = client.get("/api/thread/d", headers=auth).json()["messages"]
    assert rows[-1]["kind"] == "published" and "PR #7" in rows[-1]["payload"]


# --- canonical ThreadEvent: replay must equal the live frame (phase 2) ---------

def test_thread_event_roundtrip_replay_equals_live(tmp_path):
    """The 'works live, breaks on replay' bug class: persist the broadcast
    event, replay it, and the frame must be identical — for every payload
    shape the worker emits plus user text."""
    from paratrooper.web.app import _to_event
    from paratrooper.web.models import ResultMessage

    store = ThreadStore(tmp_path / "t.sqlite")
    results = [
        ResultMessage(job_id="j", kind="done", payload="all set"),
        ResultMessage(job_id="j", kind="update", payload="on it"),
        ResultMessage(job_id="j", kind="screenshot", payload="data:image/png;base64,AAAA"),
        ResultMessage(job_id="j", kind="pr",
                      payload={"branch": "paratrooper/x", "url": "https://github.com/o/r/pull/9"}),
        ResultMessage(job_id="j", kind="done", payload=None),
    ]
    events = [_to_event("d", r) for r in results]
    events.append(ThreadEvent(  # user text is a plain string payload
        thread_id="d", role="user", payload="hi there", ts="2026-07-07T00:00:00+00:00",
    ))
    for event in events:
        seq = store.add_message(event)
        live = {"seq": seq, **event.model_dump()}
        [(rseq, replayed)] = store.messages("d", since_seq=seq - 1)
        assert {"seq": rseq, **replayed.model_dump()} == live


def test_migration_backfills_payload_and_drops_body(tmp_path):
    """An old-schema DB (body column, no payload) must come out of ThreadStore
    boot migrated: payload backfilled for every row, JSON-in-body pr rows
    parsed, plain text kept verbatim, body column gone."""
    import sqlite3

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE messages (
            seq         INTEGER PRIMARY KEY AUTOINCREMENT,
            thread_id   TEXT NOT NULL,
            role        TEXT NOT NULL,
            body        TEXT NOT NULL DEFAULT '',
            attachments TEXT NOT NULL DEFAULT '[]',
            ts          TEXT NOT NULL,
            kind        TEXT
        );
        CREATE INDEX idx_messages_thread ON messages(thread_id, seq);
    """)
    rows = [
        ("d", "user", "hi", "[]", "2026-07-01T00:00:00Z", None),
        ("d", "user", "123", "[]", "2026-07-01T00:00:01Z", None),  # numeric text stays text
        ("d", "agent", '{"branch": "paratrooper/x", "url": "https://github.com/o/r/pull/9"}',
         "[]", "2026-07-01T00:00:02Z", "pr"),
        ("d", "agent", "", "[]", "2026-07-01T00:00:03Z", "pr"),  # pre-6da5b3c empty pr row
        ("d", "system", "job-abc", "[]", "2026-07-01T00:00:04Z", "job"),
    ]
    conn.executemany(
        "INSERT INTO messages(thread_id, role, body, attachments, ts, kind) VALUES (?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()

    store = ThreadStore(path)  # boot runs the migration
    cols = {r[1] for r in store._conn.execute("PRAGMA table_info(messages)")}
    assert "payload" in cols and "body" not in cols
    got = [m.payload for _, m in store.messages("d")]
    assert got[0] == "hi"
    assert got[1] == "123"  # NOT the number 123: non-pr rows are never JSON-parsed
    assert got[2] == {"branch": "paratrooper/x", "url": "https://github.com/o/r/pull/9"}
    assert got[3] == ""
    assert got[4] == "job-abc"
    # idempotent: reopening a migrated DB is a no-op
    store.close()
    again = ThreadStore(path)
    assert [m.payload for _, m in again.messages("d")] == got


def _dims_row(store, key):
    row = store._conn.execute(
        "SELECT width, height FROM attachments WHERE key=?", (key,)
    ).fetchone()
    return (row["width"], row["height"])


def test_migration_fills_thumb_dims_from_stored_bytes(tmp_path):
    """A preview stored before the dims columns existed must come out of the
    next boot carrying its real pixel size, measured from its own bytes. Until
    it does, thumb_dims skips the row, the client reserves a fixed 4:3 box, and
    a portrait photo opens out of a landscape crop looking squished."""
    from paratrooper.web.thumbs import make_thumbnail

    path = tmp_path / "legacy-dims.sqlite"
    portrait, _, _ = make_thumbnail(_png_bytes(size=(480, 640)))
    landscape, _, _ = make_thumbnail(_png_bytes(size=(800, 500)))

    store = ThreadStore(path)
    store.add_thumbnail("tall.webp", portrait, ts="t")  # pre-dims rows: no sizes
    store.add_thumbnail("wide.webp", landscape, ts="t")
    store.add_thumbnail("known.webp", landscape, ts="t", width=1, height=1)
    assert store.thumb_dims(["tall.webp", "wide.webp"]) == {}  # nothing to reserve from
    store.close()

    migrated = ThreadStore(path)  # boot runs the migration
    assert _dims_row(migrated, "tall.webp") == (480, 640)  # portrait stays portrait
    assert _dims_row(migrated, "wide.webp") == (800, 500)
    assert _dims_row(migrated, "known.webp") == (1, 1)  # a row with dims is never touched
    # and now the client gets a box for both, so the 4:3 fallback stops firing
    assert migrated.thumb_dims(["tall.webp", "wide.webp"]) == {
        "tall.webp": (480, 640), "wide.webp": (800, 500),
    }
    migrated.close()

    # idempotent: the second boot finds no NULL rows and changes nothing
    again = ThreadStore(path)
    assert _dims_row(again, "tall.webp") == (480, 640)
    assert _dims_row(again, "wide.webp") == (800, 500)


def test_migration_leaves_unmeasurable_thumb_null_and_still_boots(tmp_path):
    """One preview whose bytes won't decode must not take the service down or
    block its neighbours: it keeps its NULLs (the client's fixed-ratio fallback
    covers exactly that row) while every readable row still gets filled."""
    from paratrooper.web.thumbs import make_thumbnail

    path = tmp_path / "junk-dims.sqlite"
    good, _, _ = make_thumbnail(_png_bytes(size=(300, 200)))

    store = ThreadStore(path)
    store.add_thumbnail("junk.webp", b"not an image at all", ts="t")
    store.add_thumbnail("good.webp", good, ts="t")
    store.close()

    migrated = ThreadStore(path)  # must not raise
    assert _dims_row(migrated, "junk.webp") == (None, None)
    assert _dims_row(migrated, "good.webp") == (300, 200)
    assert migrated.thumb_dims(["junk.webp", "good.webp"]) == {"good.webp": (300, 200)}
    migrated.close()

    ThreadStore(path)  # the unreadable row is re-tried forever, still harmlessly


# --- pr ref must survive persistence + empty-ref publish (the replay bug) ------


def _pr_list(prs):
    import httpx as _httpx

    return lambda request: _httpx.Response(200, json=prs)


def test_find_open_pr_resolves_single_prefixed_pr():
    from paratrooper.web import publish as pub

    prs = [
        {"number": 3, "head": {"ref": "dependabot/npm"}},
        {"number": 2, "head": {"ref": "paratrooper/desert-new-photo"}},
    ]
    with _github(_pr_list(prs)) as http:
        found = pub.find_open_pr("o", "r", token="t", branch_prefix="paratrooper", client=http)
    assert found["number"] == 2


def test_find_open_pr_zero_or_many_is_an_error():
    from paratrooper.web import publish as pub

    with _github(_pr_list([])) as http, pytest.raises(PublishError, match="no open PR"):
        pub.find_open_pr("o", "r", token="t", branch_prefix="paratrooper", client=http)

    two = [
        {"number": 1, "head": {"ref": "paratrooper/a"}},
        {"number": 2, "head": {"ref": "paratrooper/b"}},
    ]
    with _github(_pr_list(two)) as http, pytest.raises(PublishError, match="2 open PRs"):
        pub.find_open_pr("o", "r", token="t", branch_prefix="paratrooper", client=http)


def test_publish_empty_ref_resolves_open_pr(client, monkeypatch):
    """A replayed pr bubble (body persisted as "" pre-fix) still publishes: the
    server resolves the one open agent PR instead of 409ing on the empty ref."""
    import paratrooper.web.app as app_mod

    monkeypatch.setenv("PARATROOPER_GITHUB_TOKEN", "tok")
    seen = {}

    def fake_find(owner, repo, *, token, branch_prefix=""):
        seen["prefix"] = branch_prefix
        return {
            "number": 2,
            "head": {
                "ref": "paratrooper/desert-new-photo",
                "sha": "c0ffee",
                "repo": {"full_name": "AsteroidHunter/webpage"},
            },
        }

    monkeypatch.setattr(app_mod, "find_open_pr", fake_find)
    monkeypatch.setattr(app_mod, "merge_pull_request", lambda *a, **kw: {"sha": "d34d"})
    auth = {"Authorization": "Bearer tok"}
    r = client.post("/api/publish", headers=auth, json={"thread_id": "d", "pr": ""})
    assert r.status_code == 200 and r.json()["merged"] is True
    assert seen["prefix"] == "paratrooper"
    rows = client.get("/api/thread/d", headers=auth).json()["messages"]
    assert "PR #2" in rows[-1]["payload"]


def test_ws_token_redacted_from_uvicorn_logs(client):
    """The /ws accept line uvicorn logs must never contain the real bearer token
    (verified leaking into Render logs on every reconnect before this filter)."""
    import logging

    lg = logging.getLogger("uvicorn.error")
    record = lg.makeRecord(
        lg.name, logging.INFO, __file__, 0,
        '%s - "WebSocket %s" [accepted]',
        ("1.2.3.4:5", "/ws?token=s3cr3ttok3n&thread=default&since=76"),
        None,
    )
    for f in lg.filters:
        f.filter(record)
    rendered = record.getMessage()
    assert "s3cr3ttok3n" not in rendered
    assert "token=REDACTED" in rendered
    assert "thread=default" in rendered  # only the secret is scrubbed


def test_publish_empty_ref_with_no_open_pr_is_409(client, monkeypatch):
    import paratrooper.web.app as app_mod

    monkeypatch.setenv("PARATROOPER_GITHUB_TOKEN", "tok")

    def none_found(*a, **kw):
        raise PublishError("no open PR to publish")

    monkeypatch.setattr(app_mod, "find_open_pr", none_found)
    auth = {"Authorization": "Bearer tok"}
    r = client.post("/api/publish", headers=auth, json={"thread_id": "d", "pr": ""})
    assert r.status_code == 409
    assert "no open PR" in r.json()["detail"]


# --- event policy + job-context projection (chat-event-refactor phase 1) -------

def test_event_policy_covers_every_kind():
    """Every ResultKind and system kind must have a policy row — a new kind
    added without one should fail here, not misbehave in the relay."""
    from typing import get_args

    from paratrooper.web.models import EVENT_POLICY, SYSTEM_KINDS, ResultKind

    for kind in [*get_args(ResultKind), *SYSTEM_KINDS]:
        assert kind in EVENT_POLICY, f"kind {kind!r} has no policy row"
    for kind, p in EVENT_POLICY.items():
        assert not (p.ephemeral and p.persist), f"{kind}: ephemeral rows must not persist"
    assert EVENT_POLICY["done"].terminal and EVENT_POLICY["error"].terminal
    assert not EVENT_POLICY["update"].terminal
    # working is the pickup watermark: it must persist (the phone derives its
    # Read receipt from stored rows on replay) and must never reach job context
    assert EVENT_POLICY["working"].persist and not EVENT_POLICY["working"].ephemeral
    assert EVENT_POLICY["working"].context == "skip"


def test_job_context_projection_skips_blobs_and_markers(tmp_path):
    """The prompt-blob defect: raw bodies pasted a multi-MB screenshot data URI
    and job-marker hex into the agent prompt as 'context'. The projection must
    keep text, compress pr rows to a short ref, and drop the rest."""
    from paratrooper.web.app import _enqueue_job

    store = ThreadStore(tmp_path / "t.sqlite")

    def add(role, payload, kind=None):
        store.add_message(ThreadEvent(
            thread_id="d", role=role, payload=payload, ts="2026-07-07T00:00:00Z", kind=kind,
        ))

    add("user", "put my desert photo up")
    add("system", "a1b2c3d4e5", kind="job")
    add("agent", None, kind="working")  # pickup watermark row: persisted, never context
    add("agent", "on it — resizing now", kind="update")
    add("agent", "data:image/png;base64," + "A" * 4096, kind="screenshot")
    add("agent", {"branch": "paratrooper/desert",
                  "url": "https://github.com/o/r/pull/9"}, kind="pr")
    add("agent", "done — PR is up", kind="done")

    class _RecordingQueue:
        def __init__(self):
            self.jobs = []

        async def enqueue(self, job):
            self.jobs.append(job)

    queue = _RecordingQueue()
    state = AppState(config=example_config(), store=store, queue=queue,
                     coordinator=_FakeCoordinator(), inbox=DiskInbox(tmp_path / "ib"))
    _run(_enqueue_job(state, "d", "job-xyz", "next request", []))

    [job] = queue.jobs
    assert job.context == [
        "user: put my desert photo up",
        "agent: on it — resizing now",
        "agent: opened PR #9",
        "agent: done — PR is up",
    ]
    joined = "\n".join(job.context)
    assert "data:" not in joined and "a1b2c3d4e5" not in joined


def test_pr_context_ref_survives_bad_payloads():
    """Backfilled pr rows can hold "" (pre-6da5b3c) or url-less dicts — the ref
    line must degrade gracefully, never crash the enqueue path."""
    from paratrooper.web.app import context_line

    def pr_row(payload):
        return ThreadEvent(thread_id="d", role="agent", payload=payload,
                           ts="2026-07-07T00:00:00Z", kind="pr")

    assert context_line(pr_row({"url": "https://github.com/o/r/pull/12"})) == "agent: opened PR #12"
    assert context_line(pr_row("https://github.com/o/r/pull/12")) == "agent: opened PR #12"
    assert context_line(pr_row("")) == "agent: opened a PR"
    assert context_line(pr_row({"branch": "x"})) == "agent: opened a PR"
    assert context_line(pr_row(None)) == "agent: opened a PR"


# --- token redaction (roadmap 5) ----------------------------------------------

def test_token_redaction_keeps_access_log_args_intact():
    """uvicorn's access formatter unpacks record.args positionally; the old
    filter nulled args after merging, crashing the formatter with a
    '--- Logging error ---' traceback on every token-bearing URL (all
    /api/thumb requests). Redact inside the tuple and keep its shape."""
    import logging as _logging

    from paratrooper.web.app import _RedactTokenFilter

    rec = _logging.LogRecord(
        "uvicorn.access", _logging.INFO, __file__, 0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/api/thumb/k.webp?token=hunter2", "1.1", 200),
        None,
    )
    assert _RedactTokenFilter().filter(rec)
    assert len(rec.args) == 5  # the formatter unpacks exactly five
    assert "hunter2" not in rec.getMessage()
    assert "token=REDACTED" in rec.getMessage()


def test_token_redaction_scrubs_argless_records():
    """The WebSocket accept line arrives pre-merged (no args) on uvicorn.error
    — the original leak the filter was built for. Still scrubbed."""
    import logging as _logging

    from paratrooper.web.app import _RedactTokenFilter

    rec = _logging.LogRecord(
        "uvicorn.error", _logging.INFO, __file__, 0,
        '1.2.3.4:0 - "WebSocket /ws?token=hunter2" [accepted]', None, None,
    )
    assert _RedactTokenFilter().filter(rec)
    assert "hunter2" not in rec.getMessage()
    assert "token=REDACTED" in rec.getMessage()


_ACCESS_FMT = '%(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'


def test_token_redaction_rebuilds_premerged_access_records():
    """The crash that outlived the first redaction fix (Render '--- Logging
    error ---' tracebacks on 404s for missing /api/thumb keys): an access
    record arriving pre-merged — msg is the whole line, args None, exactly
    what the traceback tail showed ('Message: ...token=REDACTED... 404' /
    'Arguments: None'). AccessFormatter unpacks record.args into five fields
    unconditionally, so scrubbing msg alone still dies with 'TypeError:
    cannot unpack non-iterable NoneType object'. The filter must hand the
    formatter the native five-tuple shape, token scrubbed."""
    import logging as _logging

    from uvicorn.logging import AccessFormatter

    from paratrooper.web.app import _RedactTokenFilter

    rec = _logging.LogRecord(
        "uvicorn.access", _logging.INFO, __file__, 0,
        '1.2.3.4:5 - "GET /api/thumb/0dfcd1df.jpeg?token=hunter2 HTTP/1.1" 404',
        None, None,
    )
    assert _RedactTokenFilter().filter(rec)
    line = AccessFormatter(_ACCESS_FMT, use_colors=False).format(rec)  # raised before
    assert "hunter2" not in line
    assert '1.2.3.4:5 - "GET /api/thumb/0dfcd1df.jpeg?token=REDACTED HTTP/1.1" 404' in line


def test_token_redaction_native_access_records_survive_real_formatter():
    """Native access records (five-tuple args, the shape uvicorn itself logs
    for every /api/thumb response, 404s included) must pass through the real
    AccessFormatter with only the token scrubbed — the pre-merged rebuild
    must not fire on them."""
    import logging as _logging

    from uvicorn.logging import AccessFormatter

    from paratrooper.web.app import _RedactTokenFilter

    rec = _logging.LogRecord(
        "uvicorn.access", _logging.INFO, __file__, 0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/api/thumb/gone.webp?token=hunter2", "1.1", 404),
        None,
    )
    assert _RedactTokenFilter().filter(rec)
    assert len(rec.args) == 5
    line = AccessFormatter(_ACCESS_FMT, use_colors=False).format(rec)
    assert "hunter2" not in line
    assert '1.2.3.4:5 - "GET /api/thumb/gone.webp?token=REDACTED HTTP/1.1" 404 Not Found' in line


# --- the package's own logs actually reaching the deploy logs -----------------

def test_service_logging_unmutes_the_package_under_uvicorns_config():
    """Two days of this bug were spent blind: uvicorn configures its own
    uvicorn.* loggers and leaves the root logger at WARNING with no handlers,
    so every logger.info in this package was written and thrown away, the one
    line that would have said whether the legacy-preview repair had done
    anything included. Reproduce uvicorn's own logging setup and show the
    package go from muted to audible."""
    import logging as _logging
    import logging.config as _logging_config

    from uvicorn.config import LOGGING_CONFIG

    from paratrooper.web.app import install_service_logging

    pkg = _logging.getLogger("paratrooper")
    saved_handlers, saved_level = list(pkg.handlers), pkg.level
    try:
        pkg.handlers.clear()
        pkg.setLevel(_logging.NOTSET)
        _logging_config.dictConfig(LOGGING_CONFIG)  # what uvicorn does on boot
        assert not _logging.getLogger("paratrooper.web.db").isEnabledFor(_logging.INFO)

        install_service_logging()
        assert _logging.getLogger("paratrooper.web.db").isEnabledFor(_logging.INFO)
        assert _logging.getLogger("paratrooper.web.app").isEnabledFor(_logging.INFO)

        # idempotent: the factory runs once per boot, but tests build many apps
        install_service_logging()
        install_service_logging()
        assert len(pkg.handlers) == 1  # and holddiag is not printed twice
        assert not _logging.getLogger("paratrooper.holddiag").handlers
    finally:
        pkg.handlers[:] = saved_handlers
        pkg.setLevel(saved_level)


# --- live job-marker broadcast (roadmap 7) ------------------------------------

def test_enqueue_broadcasts_job_marker_to_connected_sockets(tmp_path):
    """Read-flip bug (2026-07-30): the job marker was persisted but never
    pushed to already-connected apps, so the Delivered→Read flip could not
    happen until a force-quit re-read the thread (reconnect replay starts past
    the missed seq, so it never healed). Enqueue must broadcast the stored row,
    seq included, exactly like every other persisted event."""
    from paratrooper.web.app import _enqueue_job

    store = ThreadStore(tmp_path / "t.sqlite")

    class _RecordingQueue:
        def __init__(self):
            self.jobs = []

        async def enqueue(self, job):
            self.jobs.append(job)

    class _WS:
        def __init__(self):
            self.sent = []

        async def send_json(self, data):
            self.sent.append(data)

    ws = _WS()
    state = AppState(config=example_config(), store=store, queue=_RecordingQueue(),
                     coordinator=_FakeCoordinator(), inbox=DiskInbox(tmp_path / "ib"))
    state.sockets["d"] = {ws}
    _run(_enqueue_job(state, "d", "job-7", "hi", []))

    [frame] = ws.sent
    assert frame["kind"] == "job" and frame["role"] == "system"
    assert frame["payload"] == "job-7"
    [(stored_seq, stored)] = store.messages("d")
    assert frame["seq"] == stored_seq  # client store keys by seq; must match


# --- send order: the thread is drawn by compose time, not by write order ------
# His report off the phone: a send failed, and the next message "flies above the
# not delivered ones". That was the tail rule of 0.3.119 doing what it was
# built to do. No app the research pass could check behaves that way — Messages,
# Signal, Telegram, Google Messages and Discord all order a conversation by the
# instant the send was pressed, so a failure keeps its slot and later messages
# land below it. That instant is what ``sent_at`` carries, and a Try Again
# repeats the same one, which is how a retried message resends in place instead
# of jumping to the end.

def test_a_send_is_stored_under_its_own_compose_time(client):
    auth = {"Authorization": "Bearer tok"}
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "d", "text": "hi", "sent_at": "2026-09-07T10:00:00+00:00"},
    )
    [(_, stored)] = client.app.state.app_state.store.messages("d")
    assert stored.ts == "2026-09-07T10:00:00+00:00"


def test_a_retry_keeps_its_slot_while_taking_a_brand_new_number(client):
    auth = {"Authorization": "Bearer tok"}
    # A is composed first and fails on the phone; B is composed next and lands
    b = client.post(
        "/api/send", headers=auth,
        json={"thread_id": "d", "text": "B", "sent_at": "2026-09-07T10:00:20+00:00"},
    ).json()
    # Try Again on A: a brand new row, carrying the compose time A always had
    a = client.post(
        "/api/send", headers=auth,
        json={"thread_id": "d", "text": "A", "sent_at": "2026-09-07T10:00:10+00:00"},
    ).json()
    assert a["seq"] > b["seq"]  # written last

    # ...and drawn first, on every path the client reads the thread through
    store = client.app.state.app_state.store
    assert [m.payload for _, m in store.messages("d")] == ["A", "B"]
    assert [m.payload for _, m in store.messages_page("d")] == ["A", "B"]
    assert [m.payload for m in store.recent("d", n=10)] == ["A", "B"]
    rows = client.get("/api/thread/d", headers=auth).json()["messages"]
    assert [r["payload"] for r in rows] == ["A", "B"]


def test_a_missing_or_unreadable_compose_time_falls_back_to_the_server_clock(client):
    auth = {"Authorization": "Bearer tok"}
    # an older client sends none at all; a broken one sends nonsense
    for body in ({"thread_id": "d", "text": "old"},
                 {"thread_id": "d", "text": "bad", "sent_at": "whenever"}):
        client.post("/api/send", headers=auth, json=body)
    stamps = [m.ts for _, m in client.app.state.app_state.store.messages("d")]
    assert len(stamps) == 2
    assert all(s.startswith("20") and s.endswith("+00:00") for s in stamps)


def test_a_compose_time_from_the_future_is_clamped_to_the_server_clock(client):
    # a wrong device clock must not pin a bubble to the bottom until real time
    # catches up; the past is never clamped, because the past IS the retry
    auth = {"Authorization": "Bearer tok"}
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "d", "text": "ahead", "sent_at": "2099-01-01T00:00:00+00:00"},
    )
    [(_, stored)] = client.app.state.app_state.store.messages("d")
    assert not stored.ts.startswith("2099")


def test_a_naive_compose_time_is_read_as_utc_and_normalised(client):
    auth = {"Authorization": "Bearer tok"}
    client.post(
        "/api/send", headers=auth,
        json={"thread_id": "d", "text": "naive", "sent_at": "2026-09-07T10:00:00"},
    )
    [(_, stored)] = client.app.state.app_state.store.messages("d")
    assert stored.ts == "2026-09-07T10:00:00+00:00"


def test_history_pages_are_cut_by_number_and_sorted_by_compose_time(tmp_path):
    # the window is "the rows most recently written", which is the seq cursor;
    # the order inside it is the order the phone draws them in
    store = ThreadStore(tmp_path / "order.sqlite")

    def add(payload, ts):
        return store.add_message(
            ThreadEvent(thread_id="d", role="user", payload=payload, ts=ts)
        )

    add("one", "2026-09-07T10:00:10+00:00")
    add("two", "2026-09-07T10:00:20+00:00")
    retried = add("retry", "2026-09-07T10:00:15+00:00")  # written last, dated middle

    assert [m.payload for _, m in store.messages_page("d")] == ["one", "retry", "two"]
    # the cursor still walks by number: everything written before the retry
    assert [m.payload for _, m in store.messages_page("d", before_seq=retried)] == ["one", "two"]

