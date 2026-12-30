#!/usr/bin/env python3
"""在 WSL 中为东京 VLESS 节点维护两条已验证的移动 SSH 连接，并按负载分配新连接。"""
import argparse
import asyncio
import concurrent.futures
import contextlib
from dataclasses import dataclass, field
import http.client
import ipaddress
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import random
import shutil
import signal
import socket
import ssl
import statistics
import sys
import tempfile
import time

import yaml

HERE = Path(__file__).resolve().parent
BASE = next((p for p in HERE.parents if (p / ".config/lightsail/node.yaml").is_file()), Path.cwd())
LOCAL = HERE / ".config"
HOSTS = LOCAL / "tokyo.known_hosts"
KEY = BASE / "LightsailDefaultKey-ap-northeast-1.pem"
CORE = shutil.which("mihomo") or str(Path.home() / ".local/bin/mihomo")
BIND = "127.0.0.1"
REMOTE = """printf 'PEER %s\\n' "$SSH_CONNECTION"
while read -r request; do printf 'PEER %s\\n' "$SSH_CONNECTION"; done"""
TLS = ssl.create_default_context()
LOG = logging.getLogger("tokyo-mobile")
PROBE_PERIOD = 30
PROBE_RETRY = 5
MAX_FAILURES = 3
PEER_TIMEOUT = 6
MIN_SPACING = 60
MAX_SPACING = 120
POLL = 0.25


class Retryable(RuntimeError):
    """Only network and session failures may start a new round."""


def setup_log(persistent):
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    LOG.setLevel(logging.INFO)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    LOG.addHandler(console)
    if persistent:
        base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
        folder = Path(base) / "tokyo-mobile"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        log_file = RotatingFileHandler(
            folder / "run.log", maxBytes=256 * 1024, backupCount=2, encoding="utf-8"
        )
        log_file.setFormatter(fmt)
        LOG.addHandler(log_file)
        LOG.info("运行日志 %s", log_file.baseFilename)


def load_tokyo():
    nodes = yaml.safe_load((BASE / ".config/lightsail/node.yaml").read_text())
    (node,) = (n for n in nodes if n["name"] == "Lightsail-Tokyo")
    pinned = HOSTS.read_text().split()
    if (
        not pinned or node["server"] != pinned[0] or node["port"] != 443
        or node["type"] != "vless" or node["flow"] != "xtls-rprx-vision"
        or node.get("dialer-proxy") or not node.get("tls") or not node.get("servername")
    ):
        raise RuntimeError("东京地址或协议已变，请重新核实指纹和端口。")
    if KEY.stat().st_mode & 0o077:
        raise RuntimeError("SSH 私钥权限过宽。")
    return node


# Keep ports distinct while SSH and Mihomo are still starting up concurrently.
LEASED_PORTS = set()


@contextlib.contextmanager
def private_port():
    for _ in range(32):
        with socket.socket() as sock:
            sock.bind((BIND, 0))
            port = sock.getsockname()[1]
        if port not in LEASED_PORTS:
            break
    else:
        raise RuntimeError("无法分配独立的本地端口。")
    LEASED_PORTS.add(port)
    try:
        yield port
    finally:
        LEASED_PORTS.remove(port)


@contextlib.asynccontextmanager
async def child(argv, **kw):
    p = await asyncio.create_subprocess_exec(*argv, **kw)
    try:
        yield p
    finally:
        if p.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                p.terminate()
            try:
                await asyncio.wait_for(p.wait(), 3)
            except asyncio.TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    p.kill()
                await p.wait()
        if p.stdin:
            p.stdin.close()


async def ssh_failure(p, errors):
    # Never log raw SSH diagnostics (addresses, keys or local paths).
    if p.returncode is None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(p.wait(), 0.3)
    length = os.fstat(errors.fileno()).st_size
    message = os.pread(errors.fileno(), 8192, max(0, length - 8192)).lower()
    for marker, reason in (
        (b"host key verification failed", "SSH 主机指纹验证失败"),
        (b"identification has changed", "SSH 主机指纹发生变化"),
        (b"permission denied", "SSH 登录被拒绝"),
        (b"load key", "SSH 无法加载身份文件"),
        (b"identity file", "SSH 身份文件不可用"),
        (b"bad configuration option", "SSH 客户端选项不受支持"),
        (b"administratively prohibited", "服务端不允许所需的转发"),
    ):
        if marker in message:
            return RuntimeError(reason)
    for marker, reason in (
        (b"closed by", "SSH 报告远端关闭连接"),
        (b"connection reset", "SSH 连接被重置"),
        (b"broken pipe", "SSH 通道断开"),
        (b"not responding", "SSH 保活未收到应答"),
        (b"timed out", "SSH 连接超时"),
        (b"timeout", "SSH 等待应答超时"),
        (b"network is unreachable", "网络不可达"),
        (b"connection refused", "SSH 连接被拒绝"),
    ):
        if marker in message:
            return Retryable(reason)
    if p.returncode is None:
        return Retryable("SSH 来源应答流已关闭")
    return Retryable(f"SSH 会话结束，退出码 {p.returncode}")


async def source(p, errors, again=False, on_slow=None):
    """Send one request only. A delayed reply must not satisfy the next probe."""
    async def exchange():
        if again:
            p.stdin.write(b"peer\n")
            await p.stdin.drain()
        return await p.stdout.readline()

    request = asyncio.create_task(exchange())
    try:
        if again and on_slow:
            for attempt in range(1, MAX_FAILURES):
                done, _ = await asyncio.wait({request}, timeout=PEER_TIMEOUT)
                if done:
                    break
                on_slow(attempt)
        buf = await asyncio.wait_for(request, PEER_TIMEOUT if again else 14)
    except (BrokenPipeError, ConnectionResetError):
        raise await ssh_failure(p, errors) from None
    except asyncio.TimeoutError:
        raise Retryable("SSH 来源确认超时") from None
    finally:
        if not request.done():
            request.cancel()
            await asyncio.gather(request, return_exceptions=True)
    if not buf:
        raise await ssh_failure(p, errors)
    if len(buf) > 256 or not buf.endswith(b"\n"):
        raise RuntimeError("SSH 来源应答异常。")
    line = buf.split()
    if len(line) != 5 or line[0] != b"PEER" or line[-1] != b"22":
        raise RuntimeError("未取得 SSH 会话来源，停止转发。")
    return str(ipaddress.IPv4Address(line[1].decode())), int(line[2])


@contextlib.asynccontextmanager
async def tunnel(node, args, name, port):
    for n in range(1, args.tries + 1):
        cmd = [
            "ssh", "-4", "-T", "-x", "-a", "-F", "/dev/null", "-S", "none", "-B", args.interface,
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=7",
            "-o", "StrictHostKeyChecking=yes", "-o", "UpdateHostKeys=no",
            "-o", f"UserKnownHostsFile={HOSTS}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=3", "-i", str(KEY),
            "-L", f"{BIND}:{port}:{node['server']}:443", "ubuntu@" + node["server"], REMOTE,
        ]
        with tempfile.TemporaryFile() as errors:
            async with child(
                cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=errors, env={**os.environ, "LC_ALL": "C"}
            ) as p:
                try:
                    peer = await source(p, errors)
                except Retryable as exc:
                    LOG.warning("[%s] 第 %d/%d 次拨号失败，%s。", name, n, args.tries, exc)
                    if n == args.tries:
                        raise
                    delay = 2
                else:
                    if peer[0] == args.source:
                        LOG.info("[%s] 第 %d 次命中指定移动地址，SSH 源端口 %d。", name, n, peer[1])
                        yield p, peer, errors
                        return
                    LOG.info("[%s] 第 %d/%d 次未命中指定地址，释放连接。", name, n, args.tries)
                    delay = 0.55
        if n < args.tries:
            await asyncio.sleep(delay * random.uniform(0.75, 1.25))
    raise Retryable("本轮未命中指定移动地址，网络变更后请核对 --source")


@contextlib.asynccontextmanager
async def client(node, forward, local):
    with tempfile.TemporaryDirectory(prefix="tokyo-test-") as d:
        cfg = {
            "mode": "rule", "log-level": "silent", "ipv6": False, "allow-lan": False,
            "listeners": [{
                "name": "local", "type": "mixed", "listen": BIND,
                "port": local, "proxy": node["name"],
            }],
            "proxies": [dict(node, server=BIND, port=forward)],
            "rules": ["MATCH,REJECT"],
        }
        path = Path(d) / "client.yaml"
        with path.open("x") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
        async with child(
            [CORE, "-d", d, "-f", str(path)], stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        ) as p:
            for _ in range(60):
                if p.returncode is not None:
                    raise Retryable("临时 Mihomo 启动失败。")
                try:
                    _, writer = await asyncio.wait_for(asyncio.open_connection(BIND, local), 0.2)
                except (OSError, asyncio.TimeoutError):
                    await asyncio.sleep(0.1)
                else:
                    writer.close()
                    await writer.wait_closed()
                    break
            else:
                raise Retryable("临时监听未启动。")
            path.unlink()
            yield p


def verify(local, node):
    c = http.client.HTTPSConnection(BIND, local, context=TLS, timeout=8)
    try:
        c.set_tunnel("www.cloudflare.com", 443)
        c.request("GET", "/cdn-cgi/trace", headers={"Connection": "close"})
        r = c.getresponse()
        lines = r.read(16384).decode("ascii", "replace").splitlines()
        fields = dict(line.split("=", 1) for line in lines if "=" in line)
        if r.status != 200 or not fields.get("ip") or not fields.get("loc"):
            raise Retryable(f"出口探测无有效结果，HTTP {r.status}")
        if fields["ip"] != node["server"] or fields["loc"] != "JP":
            raise RuntimeError("出口 IP 或地区与原东京节点不符，停止转发。")
    except (OSError, http.client.HTTPException) as exc:
        raise Retryable(f"HTTPS 出口探测失败（{type(exc).__name__}）") from None
    finally:
        c.close()


def sample(local):
    c = http.client.HTTPSConnection(BIND, local, context=TLS, timeout=7)
    try:
        c.set_tunnel("cp.cloudflare.com", 443)
        ms = []
        headers = {"User-Agent": "Go-http-client/1.1", "Connection": "keep-alive"}
        for i in range(2):
            start = time.monotonic()
            c.request("HEAD", "/generate_204", headers=headers)
            r = c.getresponse()
            r.read()
            if r.status != 204 or (i == 0 and (r.will_close or c.sock is None)):
                raise RuntimeError("测速未正常完成。")
            ms.append(round((time.monotonic() - start) * 1000))
        return ms
    finally:
        c.close()


def check(local):
    vals = []
    for i in range(6):
        try:
            pair = sample(local)
            vals.append(pair)
            print(f"新连接 {i + 1}，首次 / 复用 {pair[0]} / {pair[1]} ms")
        except (OSError, RuntimeError, http.client.HTTPException) as e:
            print("未完成", i + 1, type(e).__name__)
        time.sleep(0.25)
    if not vals:
        raise RuntimeError("没有完成任何测试。")
    print("串行完成", len(vals), "/ 6，中位数", *map(statistics.median, zip(*vals)), "ms")
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        batch = list(pool.map(sample, [local] * 3))
    print("3 条并发新连接的首次 / 复用耗时（ms）", batch)
    return len(vals) == 6


@dataclass(eq=False)
class Lane:
    """One generation of an SSH session and its private mixed proxy."""
    name: str
    port: int
    ssh: asyncio.subprocess.Process
    peer: tuple
    errors: object
    core: asyncio.subprocess.Process
    healthy: bool = False
    broken: bool = False
    active: int = 0
    assigned: int = 0
    last_used: int = 0
    clients: set = field(default_factory=set)
    connected: float = field(default_factory=time.monotonic)
    slot: int = 0
    draining: bool = False

    def online(self):
        return (self.healthy and not self.broken and self.ssh.returncode is None
                and self.core.returncode is None)

    def usable(self):
        return self.online() and not self.draining

    async def check_workers(self):
        if self.ssh.returncode is not None:
            raise await ssh_failure(self.ssh, self.errors)
        if self.core.returncode is not None:
            raise Retryable(f"临时 Mihomo 退出，退出码 {self.core.returncode}")
        if self.broken:
            raise Retryable("本地代理入口不可达")

    async def verify(self, node):
        for attempt in range(1, MAX_FAILURES + 1):
            await self.check_workers()
            try:
                await asyncio.to_thread(verify, self.port, node)
            except Retryable as exc:
                # Quarantine a suspicious path without killing existing TCP streams.
                self.healthy = False
                await self.check_workers()
                LOG.warning("[%s] 通道探测失败 %d/%d，%s。", self.name, attempt, MAX_FAILURES, exc)
                if attempt == MAX_FAILURES:
                    raise Retryable("连续多次无法经移动通道验证东京出口") from None
                await asyncio.sleep(PROBE_RETRY)
            else:
                await self.check_workers()
                self.healthy = True
                return

    def slow_peer(self, attempt):
        self.healthy = False
        LOG.warning("[%s] SSH 来源应答延迟 %d 秒，暂停新分配，保留旧连接等待原应答。",
                    self.name, PEER_TIMEOUT * attempt)

    async def recheck(self, node):
        if await source(self.ssh, self.errors, again=True, on_slow=self.slow_peer) != self.peer:
            raise RuntimeError("SSH 会话来源发生变化，停止转发。")
        await self.verify(node)


async def copy_stream(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    # HTTP CONNECT and SOCKS5 both run over TCP. Preserve half-closes.
    writer.write_eof()


class Pool:
    """All routing state lives on the asyncio loop. Never replay application bytes."""

    def __init__(self, size=2):
        self.size = size
        self.epoch = time.monotonic()
        self.pair = None
        self.stagger_at = float("inf")
        self.offline = asyncio.Event()
        self.offline.set()
        self.offline_since = None
        self.available = 0
        self.dialing = {}
        self.stopping = False
        self.lanes = []
        self.sequence = 0
        self.port = None

    def pick(self):
        # A worker may have exited since the supervisor's last poll.
        if any(lane.draining and lane.online() for lane in self.lanes):
            self.rebalance()
        return min((lane for lane in self.lanes if lane.usable()),
                   key=lambda lane: (lane.active, lane.last_used), default=None)

    async def handle(self, reader, writer):
        try:
            while (lane := self.pick()) is not None:
                # Reserve before awaiting connect so a burst spreads across the pool.
                self.sequence += 1
                lane.last_used = self.sequence
                lane.active += 1
                try:
                    try:
                        up, out = await asyncio.wait_for(
                            asyncio.open_connection(BIND, lane.port), timeout=1)
                    except (OSError, asyncio.TimeoutError):
                        lane.broken = True
                        continue  # No application bytes have been read yet.
                    try:
                        if not lane.usable():
                            continue
                        lane.assigned += 1
                        lane.clients.add(asyncio.current_task())
                        pumps = [asyncio.create_task(copy_stream(reader, out)),
                                 asyncio.create_task(copy_stream(up, writer))]
                        try:
                            await asyncio.gather(*pumps)
                        finally:
                            for pump in pumps:
                                pump.cancel()
                            await asyncio.gather(*pumps, return_exceptions=True)
                    finally:
                        lane.clients.discard(asyncio.current_task())
                        out.close()
                    return
                finally:
                    lane.active -= 1
        except OSError:
            # Peer reset after forwarding started: the application must reconnect.
            pass
        finally:
            writer.close()

    def rebalance(self):
        """Keep two serving slots. A verified retiring lane can return to service."""
        free = list(range(self.size))
        for lane in sorted(self.lanes, key=lambda item: item.draining):
            if not lane.online():
                lane.draining = True
            elif free:
                if lane.draining:
                    LOG.info("[%s] 通道通过复核，恢复分配。", lane.name)
                lane.draining = False
                if lane.slot not in free:
                    lane.slot = free[0]
                free.remove(lane.slot)
            else:
                if not lane.draining:
                    LOG.info("[%s] 停止新分配，等待 %d 条已有连接结束。", lane.name, lane.active)
                lane.draining = True
        count = self.size - len(free)
        if count != self.available:
            now = time.monotonic()
            if count == 0:
                self.offline_since = now
                self.offline.set()
                LOG.warning("可用通道 0/%d，等待已验证的移动出口。", self.size)
            else:
                self.offline.clear()
                if self.offline_since is not None:
                    LOG.info("移动入口恢复，本次无可用通道 %.1f 秒。", now - self.offline_since)
                    self.offline_since = None
                LOG.info("可用通道 %d/%d，HTTP / SOCKS5 就绪 %s:%d。",
                         count, self.size, BIND, self.port)
            self.available = count
        return count

    def probe_deadline(self, lane, now):
        # Use a common clock, not the previous probe's finish time. Replacements
        # inherit the slot's phase. A draining connection checks between slots.
        offset = PROBE_PERIOD / 4 if lane.draining else lane.slot * PROBE_PERIOD / self.size
        wait = (self.epoch + offset - now) % PROBE_PERIOD
        if wait < min(2, PROBE_PERIOD / 4):
            wait += PROBE_PERIOD
        return now + wait

    @contextlib.asynccontextmanager
    async def open_lane(self, node, args, name, replace=None):
        async with contextlib.AsyncExitStack() as stack:
            forward = stack.enter_context(private_port())
            ssh, peer, errors = await stack.enter_async_context(tunnel(node, args, name, forward))
            connected = time.monotonic()
            port = stack.enter_context(private_port())
            core = await stack.enter_async_context(client(node, forward, port))
            lane = Lane(name, port, ssh, peer, errors, core, connected=connected)
            await lane.verify(node)
            if any(other.peer == peer for other in self.lanes):
                raise Retryable("SSH 来源端口重复，重新建立独立通道")
            # Never displace a good route until its replacement passes both checks.
            if replace in self.lanes and replace.usable() and self.rebalance() == self.size:
                replace.draining = True
                lane.slot = replace.slot
                LOG.info("[%s] 替补已通过验证，[%s] 等待已有连接结束。", name, replace.name)
            self.dialing.pop(name, None)
            self.lanes.append(lane)
            try:
                LOG.info("[%s] 已验证东京出口。", name)
                self.rebalance()
                yield lane
            finally:
                lane.healthy = False
                self.lanes.remove(lane)
                if not self.stopping and args.mode == "run":
                    self.rebalance()
                for task in lane.clients:
                    task.cancel()

    async def monitor(self, lane, node):
        phase = None
        while True:
            await lane.check_workers()
            if lane.draining and not lane.active:
                LOG.info("[%s] 已无业务连接，释放该路。", lane.name)
                return
            now = time.monotonic()
            if phase != (lane.slot, lane.draining):
                phase = lane.slot, lane.draining
                deadline = self.probe_deadline(lane, now)
            if now < deadline:
                await asyncio.sleep(min(POLL, deadline - now))
                continue
            await lane.recheck(node)
            self.rebalance()
            LOG.info("[%s] SSH 和东京 HTTPS 出口正常，已运行 %d 秒，活跃 %d，累计分配 %d。",
                     lane.name, time.monotonic() - lane.connected, lane.active, lane.assigned)
            deadline = self.probe_deadline(lane, time.monotonic())

    async def backoff(self, name, rounds):
        # A second failure must also wake a worker already sleeping on long backoff.
        delay = min(300, 3 * 2**min(7, rounds) * random.uniform(0.75, 1.25))
        if not self.offline.is_set():
            LOG.info("[%s] %.1f 秒后重试，若全断则提前唤醒。", name, delay)
            try:
                await asyncio.wait_for(self.offline.wait(), timeout=delay)
            except asyncio.TimeoutError:
                return
        await asyncio.sleep(random.uniform(0.5, 2.0))

    async def maintain(self, node, args, name, replace=None):
        rounds = 0
        while True:
            try:
                socket.if_nametoindex(args.interface)
            except OSError:
                LOG.warning("[%s] 指定网卡不可用，15 秒后再检查。", name)
                await asyncio.sleep(15)
                continue
            lane = None
            try:
                async with self.open_lane(node, args, name, replace) as lane:
                    await self.monitor(lane, node)
                return
            except Retryable as exc:
                if lane is not None:
                    LOG.warning("[%s] 移动通道中断，已运行 %d 秒，%s，剩余可用通道 %d/%d。",
                                name, time.monotonic() - lane.connected, exc, self.available, self.size)
                    return  # The supervisor starts a fresh dial without a backoff.
                LOG.warning("[%s] 本轮未建立通道，%s。", name, exc)
                if replace is not None:
                    return  # Optional staggering must not cause a redial loop.
                await self.backoff(name, rounds)
                rounds += 1

    def stagger_target(self, now):
        """For a close pair, warm a replacement once without delaying recovery."""
        if self.size != 2:
            return None
        pair = tuple(sorted((x for x in self.lanes if x.usable()), key=lambda x: x.connected))
        if len(pair) != 2 or pair[1].connected - pair[0].connected >= MIN_SPACING:
            return None
        if pair != self.pair:
            self.pair = pair
            self.stagger_at = pair[1].connected + random.uniform(MIN_SPACING, MAX_SPACING)
            LOG.info("两路建立时间接近，约 %.0f 秒后尝试错峰。", max(0, self.stagger_at - now))
        if now >= self.stagger_at:
            self.stagger_at = float("inf")
            return pair[1]
        return None

    async def serve(self, node, args):
        # A/B/C are physical sessions. Only two may receive new traffic. The
        # third is a candidate or is finishing streams assigned before a swap.
        names = "ABC" if self.size == 2 else "A"
        jobs = {}
        try:
            while True:
                for name, job in list(jobs.items()):
                    if job.done():
                        del jobs[name]
                        self.dialing.pop(name, None)
                        if not job.cancelled():
                            job.result()  # Propagate identity/configuration failures.
                missing = self.size - self.rebalance()
                if not missing:
                    for name, replace in list(self.dialing.items()):
                        if replace is None or replace not in self.lanes:
                            LOG.info("[%s] 已恢复双路，结束多余拨号。", name)
                            self.dialing.pop(name)
                            jobs[name].cancel()
                for name in names:
                    if name in jobs:
                        continue
                    replace = None
                    if not missing and not self.dialing:
                        replace = self.stagger_target(time.monotonic())
                    if replace is None and missing <= len(self.dialing):
                        break
                    self.dialing[name] = replace
                    LOG.info("[%s] %s。", name, "预建错峰通道" if replace else "开始补充移动通道")
                    jobs[name] = asyncio.create_task(self.maintain(node, args, name, replace))
                await asyncio.sleep(POLL)
        finally:
            self.stopping = True
            for job in jobs.values():
                job.cancel()
            await asyncio.gather(*jobs.values(), return_exceptions=True)
            self.dialing.clear()
            self.available = 0

    async def test(self, node, args, names):
        socket.if_nametoindex(args.interface)
        async with contextlib.AsyncExitStack() as stack:
            for name in names:
                await stack.enter_async_context(self.open_lane(node, args, name))
            ok = await asyncio.to_thread(check, self.port)
            for lane in self.lanes:
                await lane.recheck(node)
                if not lane.assigned:
                    raise RuntimeError(f"通道 {lane.name} 未承载测试连接。")
                LOG.info("[%s] 移动来源、源端口和东京出口保持一致，分配 %d 条连接。",
                         lane.name, lane.assigned)
            return 0 if ok else 1


async def run(node, args):
    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, current.cancel)
    pool = Pool(args.pool_size)
    names = "AB"[:args.pool_size]
    port = args.port if args.mode == "run" else 0
    async with await asyncio.start_server(pool.handle, BIND, port) as server:
        pool.port = server.sockets[0].getsockname()[1]
        if args.mode == "check":
            return await pool.test(node, args, names)
        await pool.serve(node, args)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("mode", choices=["check", "run"], nargs="?", default="check",
                    help="check 验证全部通道并测速后退出，run 持续运行并独立恢复")
    ap.add_argument("--pool-size", type=int, choices=(1, 2), default=2,
                    help="默认两条移动 SSH 通道，可用 1 对照单通道")
    ap.add_argument("--port", type=int, default=17893, help="本地 HTTP/SOCKS 端口，仅 run 模式使用")
    ap.add_argument("--interface", default="eth3")
    ap.add_argument("--tries", type=int, default=12, help="每条通道每轮最多尝试次数，run 会等待后继续下一轮")
    ap.add_argument("--source", help="已核实的移动公网 IPv4，默认读取脚本目录下的 .config/mobile-ip")
    args = ap.parse_args()
    if args.source is None:
        if not (LOCAL / "mobile-ip").is_file():
            ap.error("请用 --source 指定移动公网 IPv4，或填写脚本目录下的 .config/mobile-ip。")
        args.source = (LOCAL / "mobile-ip").read_text().strip()
    if not HOSTS.is_file():
        ap.error("请将已核实的东京 SSH 主机公钥记录放入脚本目录下的 .config/tokyo.known_hosts。")
    if not (1 <= args.tries <= 24 and 1024 <= args.port <= 65535
            and ipaddress.IPv4Address(args.source).is_global):
        ap.error("地址、端口或重试数无效。")
    setup_log(args.mode == "run")
    return asyncio.run(run(load_tokyo(), args))


if __name__ == "__main__":
    os.umask(0o077)
    sys.stdout.reconfigure(line_buffering=True)
    try:
        sys.exit(main())
    except (KeyboardInterrupt, asyncio.CancelledError):
        LOG.info("已停止。")
    except (OSError, ValueError, KeyError, RuntimeError, http.client.HTTPException, yaml.YAMLError) as e:
        reason = str(e) if isinstance(e, RuntimeError) else type(e).__name__
        if isinstance(e, OSError) and e.strerror:
            reason = e.strerror
        LOG.error("已停止，%s", reason)
        sys.exit(1)
