#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Arkadiusz Bokowy and contributors
# SPDX-License-Identifier: MIT

import asyncio
import functools
import random
import re
import socket
import sys
import unittest
from argparse import ArgumentParser
from contextlib import suppress


def if_websocket_enabled(test):
    """Run the test only if the binary supports WebSocket transport."""

    @functools.wraps(test)
    async def wrapper(self, *args, **kwargs):
        p = await asyncio.create_subprocess_exec(
            BINARY, "--help",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        stdout, stderr = await p.communicate()
        self.assertEqual(p.returncode, 0, stderr.decode(errors="replace"))
        if not re.search(rb"--web-socket(?=\s|\])", stdout):
            self.skipTest("WebSocket transport is not enabled")
        return await test(self, *args, **kwargs)

    return wrapper


class IdleWatchdog:
    """Fail a test when it makes no progress for the specified interval."""

    def __init__(self, seconds: float = 10.0):
        self.seconds = seconds
        self.timer = None

    async def __aenter__(self):
        self.timer = asyncio.timeout(self.seconds)
        await self.timer.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        try:
            return await self.timer.__aexit__(exc_type, exc, tb)
        except TimeoutError as e:
            if self.timer.expired():
                msg = f"test made no progress for {self.seconds} seconds"
                raise AssertionError(msg) from e
            raise

    def progress(self):
        self.timer.reschedule(asyncio.get_running_loop().time() + self.seconds)


class DatagramProtocol(asyncio.DatagramProtocol):
    """Protocol that allows sending and receiving data."""

    def __init__(self):
        self.received = asyncio.Queue()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        self.received.put_nowait(data)

    def error_received(self, exc):
        self.received.put_nowait(exc)

    def connection_lost(self, exc):
        self.received.put_nowait(exc)

    def sendto(self, data: bytes, addr: tuple):
        self.transport.sendto(data, addr)

    async def receive(self):
        data = await self.received.get()
        if isinstance(data, BaseException):
            raise data
        return data


class EchoDatagramProtocol(asyncio.DatagramProtocol):
    """Protocol that echoes received datagrams back to the sender."""

    def __init__(self):
        self.auto_reply = True
        self.received = asyncio.Queue()

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if self.auto_reply:
            self.transport.sendto(data, addr)
        else:
            self.received.put_nowait((data, addr))


class TunnelProcess:
    """Wrapper for a wg-tcp-tunnel that checks readiness."""

    def __init__(self, *args):
        self.output: bytes = b""
        self._ready = asyncio.Event()
        self._args = args

    async def _reader(self):
        async for line in self._proc.stdout:
            sys.stdout.buffer.write(line)
            if b"ready to accept connections" in line:
                self._ready.set()
            sys.stdout.flush()
            self.output += line

    async def start(self, ready=False):
        """Start the process and optionally wait for it to be ready."""
        self._proc = await asyncio.create_subprocess_exec(
            BINARY, "-vvv", *self._args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        self._task = asyncio.create_task(self._reader())
        if ready:
            await self._ready.wait()
            self._ready.clear()

    async def stop(self):
        """Gracefully stop the process."""
        with suppress(ProcessLookupError):
            self.terminate()
        try:
            async with asyncio.timeout(3):
                return await self.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                self.kill()
        return await self.wait()

    def terminate(self):
        self._proc.terminate()

    def kill(self):
        self._proc.kill()

    async def wait(self):
        code = await self._proc.wait()
        await self._task
        return code


class TunnelEndToEndTest(unittest.IsolatedAsyncioTestCase):
    """End-to-end tests for the wg-tcp-tunnel executable."""

    async def asyncSetUp(self):
        """Set up the test environment."""

        self.processes = set()
        self.transports = []
        self.addAsyncCleanup(self.cleanup)

        loop = asyncio.get_running_loop()

        # Create echo protocol which replies received data.
        t, self.echo = await loop.create_datagram_endpoint(
            EchoDatagramProtocol, local_addr=(HOST, 0))
        self.echo_port = t.get_extra_info("sockname")[1]
        self.transports.append(t)

        # Create sender/receiver protocol.
        t, self.endpoint = await loop.create_datagram_endpoint(
            DatagramProtocol, local_addr=(HOST, 0))
        self.transports.append(t)

    async def cleanup(self):
        for p in list(self.processes):
            with suppress(Exception):
                await self.stop(p)
        for t in self.transports:
            t.close()

    async def wgtt(self, *args, ready=False):
        self.processes.add(p := TunnelProcess(*args))
        await p.start(ready=ready)
        return p

    async def stop(self, p: TunnelProcess):
        self.processes.remove(p)
        await p.stop()

    async def tunnel(self, *options):
        """Start TCP-to-UDP and UDP-to-TCP tunnels with the given options."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((HOST, 0))
            server_port = s.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((HOST, 0))
            client_port = s.getsockname()[1]
        server = await self.wgtt(
            f"--src-tcp={HOST}:{server_port}",
            f"--dst-udp={HOST}:{self.echo_port}",
            *options, ready=True)
        server.address = (HOST, server_port)
        client = await self.wgtt(
            f"--src-udp={HOST}:{client_port}",
            f"--dst-tcp={HOST}:{server_port}",
            *options, ready=True)
        client.address = (HOST, client_port)
        return server, client

    async def test_command_line_options(self):

        p = await self.wgtt("--version")
        self.assertEqual(await p.wait(), 0)
        self.assertRegex(p.output, rb"wg-tcp-tunnel \d+\.\d+\.\d+")

        p = await self.wgtt()
        self.assertNotEqual(await p.wait(), 0)
        self.assertRegex(p.output, rb"one of .* must be given")

        p = await self.wgtt("--src-tcp=invalid")
        self.assertNotEqual(await p.wait(), 0)
        self.assertIn(b"unable to split IP address and port", p.output)

        p = await self.wgtt("--src-tcp=invalid:1234")
        self.assertNotEqual(await p.wait(), 0)
        self.assertRegex(p.output, rb"the IP address .* is invalid")

    async def test_basic_round_trip(self):
        async with IdleWatchdog():
            _, client = await self.tunnel()
            self.endpoint.sendto(b"ping", client.address)
            self.assertEqual(await self.endpoint.receive(), b"ping")

    @if_websocket_enabled
    async def test_websocket_basic_round_trip(self):
        async with IdleWatchdog():
            _, client = await self.tunnel("--web-socket")
            self.endpoint.sendto(b"ping", client.address)
            self.assertEqual(await self.endpoint.receive(), b"ping")

    @if_websocket_enabled
    async def test_websocket_headers(self):
        async with IdleWatchdog():
            _, client = await self.tunnel("--web-socket",
                                          "-H", "X-Event: Tiananmen Incident",
                                          "-H", "X-Event-Date: 35 May 1989")
            self.endpoint.sendto(b"ping", client.address)
            self.assertEqual(await self.endpoint.receive(), b"ping")

    async def test_client_reconnect(self):
        async with IdleWatchdog():
            server, client = await self.tunnel()
            self.endpoint.sendto(b"jin", client.address)
            self.assertEqual(await self.endpoint.receive(), b"jin")
            # Restart the server and check that the client reconnects.
            await server.stop()
            await server.start(ready=True)
            self.endpoint.sendto(b"ping", client.address)
            self.assertEqual(await self.endpoint.receive(), b"ping")

    async def test_large_datagrams(self):
        async with IdleWatchdog() as wdg:
            _, client = await self.tunnel()
            for size in (0x1000, 0x1800, 0x2000, 0xFFA0):
                data = random.randbytes(size)
                self.endpoint.sendto(data, client.address)
                self.assertEqual(await self.endpoint.receive(), data)
                wdg.progress()

    async def test_tcp_keepalive(self):
        async with IdleWatchdog():
            _, client = await self.tunnel("--tcp-keep-alive=1")
            self.endpoint.sendto(b"jin", client.address)
            self.assertEqual(await self.endpoint.receive(), b"jin")
            # Wait a bit longer than the keep-alive to check that
            # the TCP keep-alive did not break the connection.
            await asyncio.sleep(2.5)
            self.endpoint.sendto(b"ping", client.address)
            self.assertEqual(await self.endpoint.receive(), b"ping")

    async def test_heavy_load(self):
        async with IdleWatchdog() as wdg:
            _, client = await self.tunnel()
            for _ in range(1000):
                data = random.randbytes(random.randint(1, 0x1000))
                self.endpoint.sendto(data, client.address)
                self.assertEqual(await self.endpoint.receive(), data)
                wdg.progress()


parser = ArgumentParser(add_help=False, allow_abbrev=False)
parser.add_argument("--exec", default="wg-tcp-tunnel",
                    help="path to the wg-tcp-tunnel executable")
parser.add_argument("--host", default="127.0.0.1",
                    help="host to use for bindings (default: %(default)s)")

args, extras = parser.parse_known_args()
BINARY = args.exec
HOST = args.host

if "-h" in extras or "--help" in extras:
    parser.print_help()
    print()
    print("### UNITTEST HELP ###")
    print()

unittest.main(argv=[sys.argv[0], *extras])
