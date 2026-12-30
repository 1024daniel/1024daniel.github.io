"""Offline regression tests. Only loopback sockets, no SSH or live credentials."""
import asyncio
import contextlib
import logging
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

import tokyo_mobile as app


PEER = ("192.0.2.10", 50111)
REMOTE = {"server": "192.0.2.11"}


def process():
    return Mock(returncode=None, wait=AsyncMock())


def lane(name="A", port=31001):
    return app.Lane(name, port, process(), PEER, None, process(), healthy=True)


class MobileTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.args = SimpleNamespace(
            interface="eth-test", source=PEER[0], port=17893, mode="run", tries=2, pool_size=2
        )
        self.lane = lane()
        self.ssh = self.lane.ssh
        self.errors = self.lane.errors = self.enterContext(tempfile.TemporaryFile())
        self.pool = app.Pool()
        self.pool.port = self.args.port
        self.enterContext(patch.object(app.socket, "if_nametoindex", return_value=1))
        self.enterContext(patch.object(app, "LOG", Mock(spec=logging.Logger)))

    async def source_eof(self, message):
        self.errors.seek(0)
        self.errors.truncate()
        self.errors.write(message)
        self.errors.flush()
        self.ssh.stdout.readline = AsyncMock(return_value=b"")
        return await app.source(self.ssh, self.errors)

    async def test_remote_close_during_setup_is_recoverable(self):
        with self.assertRaisesRegex(app.Retryable, "远端关闭") as caught:
            await self.source_eof(b"Connection closed by 192.0.2.11 port 22")
        self.assertNotIn(REMOTE["server"], str(caught.exception))

    async def test_authentication_errors_are_fatal(self):
        for text in (b"Host key verification failed.", b"Permission denied (publickey)."):
            with self.subTest(text=text), self.assertRaises(RuntimeError) as caught:
                await self.source_eof(text)
            self.assertNotIsInstance(caught.exception, app.Retryable)

    async def test_redial_after_ssh_failure_uses_only_verified_source(self):
        with patch.object(app, "child", side_effect=lambda *a, **kw: contextlib.nullcontext(self.ssh)), \
             patch.object(app, "source", side_effect=[app.Retryable("closed"), PEER]) as src, \
             patch.object(asyncio, "sleep"):
            async with app.tunnel(REMOTE, self.args, "A", 31002) as (_, peer, _):
                self.assertEqual(peer, PEER)
            self.assertEqual(src.await_count, 2)

    async def test_wrong_source_never_opens_proxy(self):
        with patch.object(app, "child", side_effect=lambda *a, **kw: contextlib.nullcontext(self.ssh)), \
             patch.object(app, "source", return_value=("192.0.2.22", 50222)), \
             patch.object(asyncio, "sleep"), patch.object(app, "client") as client, \
             self.assertRaisesRegex(app.Retryable, "未命中"):
            async with self.pool.open_lane(REMOTE, self.args, "A"):
                self.fail("unexpected forwarding")
        client.assert_not_called()
        self.assertFalse(self.pool.lanes)

    async def test_failed_probe_is_quarantined_until_revalidated(self):
        other = lane("B")
        self.pool.lanes = [self.lane, other]
        self.assertIs(self.pool.pick(), self.lane)

        async def during_retry(_):
            self.assertIs(self.pool.pick(), other)

        with patch.object(app, "verify", side_effect=[app.Retryable("reset"), None]) as probe, \
             patch.object(asyncio, "sleep", side_effect=during_retry):
            await self.lane.verify(REMOTE)
            self.assertEqual(probe.call_count, 2)
            self.assertIs(self.pool.pick(), self.lane)

    async def test_stalled_forward_triggers_redial_after_three_failures(self):
        with patch.object(asyncio, "sleep"), \
             patch.object(app, "verify", side_effect=app.Retryable("reset")) as probe, \
             self.assertRaisesRegex(app.Retryable, "连续"):
            await self.lane.verify(REMOTE)
        self.assertEqual(probe.call_count, 3)
        self.assertFalse(self.lane.usable())

    async def test_unexpected_exit_or_changed_peer_stops(self):
        with patch.object(app, "verify", side_effect=RuntimeError("wrong exit")) as probe, \
             self.assertRaisesRegex(RuntimeError, "wrong exit") as caught:
            await self.lane.verify(REMOTE)
        self.assertNotIsInstance(caught.exception, app.Retryable)
        self.assertEqual(probe.call_count, 1)
        with patch.object(app, "source", return_value=(PEER[0], 60606)), \
             self.assertRaisesRegex(RuntimeError, "来源") as caught:
            await self.lane.recheck(REMOTE)
        self.assertNotIsInstance(caught.exception, app.Retryable)

    async def test_ssh_and_core_exit_both_recover(self):
        self.pool.lanes = [self.lane, lane("B")]
        for child in (self.ssh, self.lane.core):
            with self.subTest(child=child):
                child.returncode = 255
                self.assertEqual(self.pool.pick().name, "B")
                with self.assertRaises(app.Retryable):
                    await self.lane.check_workers()
                child.returncode = None

    async def test_rounds_back_off_independently(self):
        self.pool.lanes = [self.lane]
        with patch.object(self.pool, "open_lane", side_effect=[
                app.Retryable("closed"), app.Retryable("miss"), RuntimeError("stop")
        ]), patch.object(self.pool, "backoff") as pause, self.assertRaisesRegex(RuntimeError, "stop"):
            await self.pool.maintain(REMOTE, self.args, "B")
        self.assertEqual(pause.await_args_list, [call("B", 0), call("B", 1)])
        self.assertIs(self.pool.pick(), self.lane)

    async def test_slow_peer_waits_for_one_reply_and_checks_exit(self):
        arrived = asyncio.Event()
        self.ssh.stdin.drain = AsyncMock()
        self.ssh.stdout.readline = AsyncMock(return_value=b"PEER 192.0.2.10 50111 192.0.2.11 22\n")

        async def delayed_probe(tasks, timeout):
            self.assertEqual(timeout, app.PEER_TIMEOUT)
            if not arrived.is_set():
                arrived.set()
                return set(), tasks
            self.assertFalse(self.lane.usable())
            return tasks, set()

        with patch.object(asyncio, "wait", side_effect=delayed_probe), \
             patch.object(app, "verify") as probe:
            await self.lane.recheck(REMOTE)
        self.ssh.stdin.write.assert_called_once_with(b"peer\n")
        self.ssh.stdout.readline.assert_awaited_once()
        probe.assert_called_once_with(self.lane.port, REMOTE)
        self.assertTrue(self.lane.usable())

    async def test_persistent_peer_timeout_is_bounded(self):
        self.ssh.stdin.drain = AsyncMock()
        self.ssh.stdout.readline = asyncio.Event().wait
        with patch.object(app, "PEER_TIMEOUT", 0.01), patch.object(app, "verify") as probe, \
             self.assertRaisesRegex(app.Retryable, "来源确认超时"):
            await asyncio.wait_for(self.lane.recheck(REMOTE), 1)
        probe.assert_not_called()
        self.ssh.stdin.write.assert_called_once_with(b"peer\n")
        self.assertFalse(self.lane.usable())

    async def test_last_route_loss_wakes_long_backoff(self):
        self.pool.lanes = [self.lane]
        self.pool.rebalance()
        with patch.object(app.random, "uniform", side_effect=[1.0, 0.01]) as jitter:
            sleeper = asyncio.create_task(self.pool.backoff("B", 6))
            await asyncio.sleep(0.01)
            self.assertFalse(sleeper.done())
            self.lane.healthy = False
            self.pool.rebalance()
            await asyncio.wait_for(sleeper, 0.5)
            self.assertEqual(jitter.call_count, 2)

    async def test_probe_slots_remain_staggered_across_reconnects(self):
        self.pool.epoch = 100
        self.pool.lanes = [self.lane, lane("B")]
        self.pool.rebalance()
        self.assertEqual(self.pool.probe_deadline(self.lane, 105), 130)
        self.assertEqual(self.pool.probe_deadline(self.pool.lanes[1], 107), 115)
        self.pool.lanes[0] = lane("C")
        self.pool.rebalance()
        self.assertEqual(self.pool.probe_deadline(self.pool.lanes[0], 139), 160)
        self.assertEqual(self.pool.probe_deadline(self.pool.lanes[1], 140), 145)

    async def test_only_attempt_spacing_once_per_close_pair(self):
        a, b = lane(), lane("B")
        a.connected, b.connected = 0, 1
        self.pool.lanes = [a, b]
        with patch.object(app.random, "uniform", return_value=90):
            self.assertIsNone(self.pool.stagger_target(10))
            self.assertIs(self.pool.stagger_target(91), b)
            self.assertIsNone(self.pool.stagger_target(999))
            c = lane("C")
            c.connected = 100
            self.pool.lanes = [a, c]
            self.assertIsNone(self.pool.stagger_target(999))

    async def test_failed_hot_replacement_leaves_both_originals(self):
        self.pool.lanes = [self.lane, lane("B")]
        self.pool.rebalance()
        with patch.object(self.pool, "open_lane", side_effect=app.Retryable("miss")) as attempt, \
             patch.object(self.pool, "backoff") as backoff:
            await self.pool.maintain(REMOTE, self.args, "C", self.lane)
        attempt.assert_called_once()
        backoff.assert_not_called()
        self.assertTrue(all(lane.usable() for lane in self.pool.lanes))

    async def test_single_mode_never_starts_a_second_dial(self):
        self.args.pool_size = 1
        pool = app.Pool(1)
        pool.port = self.args.port
        started = asyncio.Event()

        async def monitor(current, node):
            started.set()
            await asyncio.Event().wait()

        with patch.object(app, "POLL", 0.005), \
             patch.object(app, "tunnel", return_value=contextlib.nullcontext(
                 (self.ssh, PEER, self.errors))) as dial, \
             patch.object(app, "client", return_value=contextlib.nullcontext(process())), \
             patch.object(app, "verify"), patch.object(pool, "monitor", side_effect=monitor):
            runner = asyncio.create_task(pool.serve(REMOTE, self.args))
            try:
                await asyncio.wait_for(started.wait(), 1)
                pool.lanes[0].slow_peer(1)
                await asyncio.sleep(0.03)
                dial.assert_called_once()
                self.assertIsNone(pool.pick())
            finally:
                runner.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await runner
        self.assertFalse(app.LEASED_PORTS)

    async def test_zero_route_time_is_reported_once_on_recovery(self):
        self.pool.lanes = [self.lane]
        self.pool.rebalance()
        self.lane.healthy = False
        self.assertEqual(self.pool.rebalance(), 0)
        timestamp = self.pool.offline_since
        self.pool.rebalance()
        self.assertEqual(self.pool.offline_since, timestamp)
        self.lane.healthy = True
        self.assertEqual(self.pool.rebalance(), 1)
        self.pool.rebalance()
        self.assertIsNone(self.pool.offline_since)
        messages = [item.args[0] for item in app.LOG.info.call_args_list]
        self.assertEqual(sum("本次无可用通道" in message for message in messages), 1)

    async def test_check_stays_one_round(self):
        with patch.object(app, "tunnel", side_effect=app.Retryable("miss")) as dial, \
             self.assertRaises(app.Retryable):
            await self.pool.test(REMOTE, self.args, "AB")
        dial.assert_called_once()
        self.assertFalse(app.LEASED_PORTS)

    async def test_duplicate_session_never_enters_pool(self):
        self.pool.lanes = [self.lane]
        values = self.ssh, PEER, self.errors
        with patch.object(app, "tunnel", return_value=contextlib.nullcontext(values)), \
             patch.object(app, "client", return_value=contextlib.nullcontext(process())), \
             patch.object(app, "verify"), self.assertRaisesRegex(app.Retryable, "重复"):
            async with self.pool.open_lane(REMOTE, self.args, "B"):
                self.fail("same session accepted twice")
        self.assertEqual(self.pool.lanes, [self.lane])
        self.assertFalse(app.LEASED_PORTS)

    async def test_least_active_then_least_recent(self):
        second = lane("B")
        self.pool.lanes = [self.lane, second]
        second.last_used = 10
        self.assertIs(self.pool.pick(), self.lane)
        self.lane.active = 3
        self.assertIs(self.pool.pick(), second)
        second.broken = True
        self.assertIs(self.pool.pick(), self.lane)
        self.lane.healthy = False
        self.assertIsNone(self.pool.pick())


class SupervisorTests(unittest.IsolatedAsyncioTestCase):
    """Exercise admission, replacement and cleanup with controlled child lifetimes."""

    async def asyncSetUp(self):
        self.pool = app.Pool()
        self.pool.port = 17893
        self.args = SimpleNamespace(interface="eth-test", tries=2, pool_size=2, mode="run")
        self.opened = []
        self.closed = []
        self.allow_c = asyncio.Event()
        self.serial = 0

        @contextlib.asynccontextmanager
        async def fake_tunnel(node, args, name, port):
            self.serial += 1
            peer = (PEER[0], 50000 + self.serial)
            self.opened.append(name)
            try:
                if name == "C":
                    await self.allow_c.wait()
                yield process(), peer, None
            finally:
                self.closed.append(name)

        self.enterContext(patch.object(app, "tunnel", fake_tunnel))
        self.enterContext(patch.object(app, "client", side_effect=lambda *a: contextlib.nullcontext(process())))
        self.enterContext(patch.object(app, "verify"))
        self.enterContext(patch.object(app, "POLL", 0.01))
        self.enterContext(patch.object(app, "LOG", Mock(spec=logging.Logger)))
        self.enterContext(patch.object(app.socket, "if_nametoindex", return_value=1))
        self.runner = asyncio.create_task(self.pool.serve(REMOTE, self.args))
        self.addAsyncCleanup(self.shutdown)
        await self.until(lambda: self.pool.available == 2 and self.pool.pair)
        self.a, self.b = self.pool.pair

    async def shutdown(self):
        self.runner.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.runner
        self.assertFalse(self.pool.lanes)
        self.assertFalse(self.pool.dialing)
        self.assertFalse(app.LEASED_PORTS)
        self.assertCountEqual(self.opened, self.closed)

    async def until(self, condition):
        async with asyncio.timeout(3):
            while not condition():
                if self.runner.done():
                    self.runner.result()
                    self.fail("supervisor exited")
                self.assertLessEqual(len(self.opened) - len(self.closed), 3)
                self.assertLessEqual(sum(l.usable() for l in self.pool.lanes), 2)
                await asyncio.sleep(0.005)

    async def test_swap_preserves_active_streams_and_releases_idle_lane(self):
        self.b.active = 1
        self.pool.stagger_at = 0
        await self.until(lambda: "C" in self.opened)
        self.assertTrue(self.a.usable() and self.b.usable())
        self.allow_c.set()
        await self.until(lambda: self.b.draining and len(self.pool.lanes) == 3)
        c = next(x for x in self.pool.lanes if x.name == "C")
        self.assertTrue(c.usable() and self.a.usable())
        self.assertNotEqual(c.slot, self.a.slot)
        self.assertNotIn(self.b.name, self.closed)
        self.b.active = 0
        await self.until(lambda: self.b.name in self.closed)
        self.assertEqual(self.pool.available, 2)
        self.assertEqual(self.pool.lanes, [self.a, c])

    async def test_draining_lane_can_resume_if_successor_fails(self):
        self.b.active = 1
        self.pool.stagger_at = 0
        self.allow_c.set()
        await self.until(lambda: self.b.draining)
        c = next(x for x in self.pool.lanes if x.name == "C")
        c.core.returncode = 1
        await self.until(lambda: c not in self.pool.lanes)
        self.assertTrue(self.a.usable() and self.b.usable())
        self.assertEqual(self.opened, ["A", "B", "C"])

    async def test_transient_quarantine_cancels_spare(self):
        self.a.active = 1
        self.a.slow_peer(1)
        await self.until(lambda: "C" in self.opened)
        self.assertIs(self.pool.pick(), self.b)
        self.a.healthy = True
        await self.until(lambda: "C" in self.closed)
        self.assertEqual(self.pool.available, 2)
        self.assertTrue(self.a.usable())

    async def test_simultaneous_exit_refills_without_waiting_for_spacing(self):
        self.allow_c.set()
        self.a.core.returncode = self.b.core.returncode = 1
        await self.until(lambda: self.a not in self.pool.lanes and self.b not in self.pool.lanes
                         and self.pool.available == 2)
        self.assertGreaterEqual(len(self.opened), 4)
        self.assertEqual(len(self.pool.lanes), 2)


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pool = app.Pool()
        self.received = []

        async def start(handler):
            s = await self.enterAsyncContext(await asyncio.start_server(handler, app.BIND, 0))
            return s, s.sockets[0].getsockname()[1]

        def backend(name):
            async def echo(reader, writer):
                try:
                    while data := await reader.readline():
                        self.received.append((name, data))
                        if data == b"close\n":
                            break
                        writer.write(name + data)
                        await writer.drain()
                finally:
                    writer.close()
            return echo

        self.a_server, a = await start(backend(b"A"))
        _, b = await start(backend(b"B"))
        self.a, self.b = self.pool.lanes = [lane("A", a), lane("B", b)]
        _, self.port = await start(self.pool.handle)

    async def connect(self):
        r, w = await asyncio.open_connection(app.BIND, self.port)
        self.addCleanup(w.close)
        return r, w

    async def send(self, pair, data=b"request\n"):
        reader, writer = pair
        writer.write(data)
        await writer.drain()
        return await asyncio.wait_for(reader.readline(), 2)

    async def test_survivor_keeps_existing_and_new_connections(self):
        first, second = await self.connect(), await self.connect()
        self.assertEqual(await self.send(first), b"Arequest\n")
        self.assertEqual(await self.send(second), b"Brequest\n")
        self.a.ssh.returncode = 255
        self.assertEqual(await self.send(await self.connect()), b"Brequest\n")
        self.assertEqual(await self.send(second, b"more\n"), b"Bmore\n")
        self.pool.lanes[0] = lane("A", self.a.port)
        self.assertEqual(await self.send(await self.connect()), b"Arequest\n")

    async def test_connect_refused_tries_another_before_reading(self):
        self.a_server.close()
        await self.a_server.wait_closed()
        self.assertEqual(await self.send(await self.connect()), b"Brequest\n")
        self.assertEqual(self.received, [(b"B", b"request\n")])
        self.assertTrue(self.a.broken)
        self.assertEqual(self.a.active, 0)

    async def test_never_replay_after_forwarding(self):
        pair = await self.connect()
        self.assertEqual(await self.send(pair, b"close\n"), b"")
        self.assertEqual(self.received, [(b"A", b"close\n")])
        self.assertEqual(self.b.assigned, 0)

    async def test_no_healthy_lane_fails_closed(self):
        self.a.healthy = self.b.healthy = False
        reader, _ = await self.connect()
        self.assertEqual(await asyncio.wait_for(reader.read(1), 2), b"")
        self.assertEqual(self.received, [])

    async def test_tcp_half_close_preserves_response_and_releases_count(self):
        reader, writer = await self.connect()
        writer.write(b"payload\n")
        writer.write_eof()
        self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"Apayload\n")
        for _ in range(50):
            if self.a.active == 0:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.a.active, 0)
        self.assertFalse(self.a.clients)


if __name__ == "__main__":
    unittest.main()
