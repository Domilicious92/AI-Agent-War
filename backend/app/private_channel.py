"""Bounded Linux local handoff over a trusted launcher-owned connected socket."""

import re
import socket
import struct
import time

from app.launcher_handoff import deliver_bootstrap_challenge
from app.local_bootstrap import LocalBootstrap


def deliver_over_local_socket(
    bootstrap: LocalBootstrap,
    channel: socket.socket,
    *,
    expected_pid: int,
    expected_uid: int,
    timeout_seconds: float = 2.0,
) -> None:
    """Authenticate the peer and require acknowledgment before activation.

    The launcher owns the connected socket and obtains the expected identity
    independently. Linux peer credentials are not a sandbox or browser login.
    The caller must exclusively own the socket for the duration of handoff.
    """
    if (
        not hasattr(socket, "SO_PEERCRED")
        or channel.family != socket.AF_UNIX
        or channel.type != socket.SOCK_STREAM
        or type(expected_pid) is not int
        or expected_pid <= 0
        or type(expected_uid) is not int
        or expected_uid < 0
        or not 0 < timeout_seconds <= 10
    ):
        raise ValueError("Invalid private channel configuration")

    credentials = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    peer_pid, peer_uid, _ = struct.unpack("3i", credentials)
    if (peer_pid, peer_uid) != (expected_pid, expected_uid):
        raise PermissionError("Unexpected local peer")

    previous_timeout = channel.gettimeout()
    deadline = time.monotonic() + timeout_seconds

    def remaining() -> float:
        duration = deadline - time.monotonic()
        if duration <= 0:
            raise TimeoutError("Private channel deadline exceeded")
        return duration

    def deliver(token: str) -> None:
        channel.settimeout(remaining())
        channel.sendall(token.encode("ascii") + b"\n")
        channel.settimeout(remaining())
        if channel.recv(1) != b"\x06":
            raise ValueError("Private channel acknowledgment missing")
        remaining()

    def notify_ready() -> None:
        # The recipient must wait for this byte before attempting exchange.
        channel.settimeout(remaining())
        channel.sendall(b"\x01")

    try:
        deliver_bootstrap_challenge(bootstrap, deliver, notify_ready=notify_ready)
    finally:
        channel.settimeout(previous_timeout)


def receive_over_local_socket(
    channel: socket.socket,
    *,
    expected_pid: int,
    expected_uid: int,
    timeout_seconds: float = 2.0,
) -> str:
    """Receive a bootstrap token only from the trusted peer and after READY.

    The caller exclusively owns a fresh connected socket and independently
    establishes the expected identity. Never log the returned credential.
    """
    if (
        not hasattr(socket, "SO_PEERCRED")
        or channel.family != socket.AF_UNIX
        or channel.type != socket.SOCK_STREAM
        or type(expected_pid) is not int
        or expected_pid <= 0
        or type(expected_uid) is not int
        or expected_uid < 0
        or not 0 < timeout_seconds <= 10
    ):
        raise ValueError("Invalid private channel configuration")

    credentials = channel.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    peer_pid, peer_uid, _ = struct.unpack("3i", credentials)
    if (peer_pid, peer_uid) != (expected_pid, expected_uid):
        raise PermissionError("Unexpected local peer")

    previous_timeout = channel.gettimeout()
    deadline = time.monotonic() + timeout_seconds

    def remaining() -> float:
        duration = deadline - time.monotonic()
        if duration <= 0:
            raise TimeoutError("Private channel deadline exceeded")
        return duration

    try:
        # Read exactly the fixed-size frame without buffering subsequent bytes.
        frame = bytearray()
        while len(frame) < 44:
            channel.settimeout(remaining())
            chunk = channel.recv(44 - len(frame))
            if not chunk:
                raise ValueError("Incomplete private channel frame")
            frame.extend(chunk)
        if re.fullmatch(rb"[A-Za-z0-9_-]{43}\n", frame) is None:
            raise ValueError("Invalid private channel frame")
        channel.settimeout(remaining())
        channel.sendall(b"\x06")
        channel.settimeout(remaining())
        if channel.recv(1) != b"\x01":
            raise ValueError("Private channel readiness missing")
        remaining()
        return frame[:-1].decode("ascii")
    finally:
        channel.settimeout(previous_timeout)
