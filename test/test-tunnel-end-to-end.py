#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Arkadiusz Bokowy and contributors
# SPDX-License-Identifier: MIT

import asyncio
import functools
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
        self._ready = asyncio.Event()
        self._args = args

    async def start(self):
        self._proc = await asyncio.create_subprocess_exec(
            BINARY, "-vvv", *self._args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        self._task = asyncio.create_task(self._reader())
        await self._ready.wait()

    async def _reader(self):
        async for line in self._proc.stdout:
            sys.stdout.buffer.write(line)
            if b"ready to accept connections" in line:
                self._ready.set()
            sys.stdout.flush()

    def terminate(self):
        self._proc.terminate()

    def kill(self):
        self._proc.kill()

    async def wait(self):
        code = await self._proc.wait()
        await self._pump_task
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

    async def start(self, *args):
        self.processes.add(p := TunnelProcess(*args))
        await p.start()
        return p

    async def stop(self, p: TunnelProcess):
        with suppress(ProcessLookupError):
            p.terminate()
        try:
            async with asyncio.timeout(3):
                await p.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                p.kill()
            await p.wait()
        self.processes.remove(p)

    async def tunnel(self, *options):
        """Start TCP-to-UDP and UDP-to-TCP tunnels with the given options."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((HOST, 0))
            server_port = s.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((HOST, 0))
            client_port = s.getsockname()[1]
        server = await self.start(
            f"--src-tcp={HOST}:{server_port}",
            f"--dst-udp={HOST}:{self.echo_port}",
            *options)
        server.address = (HOST, server_port)
        client = await self.start(
            f"--src-udp={HOST}:{client_port}",
            f"--dst-tcp={HOST}:{server_port}",
            *options)
        client.address = (HOST, client_port)
        return server, client

    async def test_basic_round_trip(self):
       async with IdleWatchdog():
           _, client = await self.tunnel()
           self.endpoint.sendto(b"ping", client.address)
           self.assertEqual(await self.endpoint.receive(), b"ping")

    @if_websocket_enabled
    async def test_basic_round_trip_websocket(self):
       async with IdleWatchdog():
           _, client = await self.tunnel("--web-socket")
           self.endpoint.sendto(b"ping", client.address)
           self.assertEqual(await self.endpoint.receive(), b"ping")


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
