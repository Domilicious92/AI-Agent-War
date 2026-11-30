"""Regression tests for the Linux private bootstrap transport."""

import os
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.local_bootstrap import LocalBootstrap
from app.private_channel import deliver_over_local_socket, receive_over_local_socket
from app.sessions import SessionStore

pytestmark = pytest.mark.skipif(
    not hasattr(socket, "SO_PEERCRED"), reason="Linux peer credentials required"
)


@pytest.mark.parametrize("acknowledgment", [b"\x06", b"\x15", b""])
def test_acknowledgment_controls_activation(acknowledgment):
    bootstrap = LocalBootstrap(SessionStore(), "owner")
    sender, receiver = socket.socketpair()
    with sender, receiver, ThreadPoolExecutor(max_workers=1) as executor:
        receiver.settimeout(2)

        def receive():
            with receiver.makefile("rb") as stream:
                token = stream.readline(129).strip().decode("ascii")
                assert bootstrap.exchange(token) is None
                if acknowledgment:
                    receiver.sendall(acknowledgment)
                    if acknowledgment == b"\x06":
                        assert stream.read(1) == b"\x01"
                else:
                    receiver.shutdown(socket.SHUT_WR)
                return token

        future = executor.submit(receive)
        arguments = {"expected_pid": os.getpid(), "expected_uid": os.getuid()}
        if acknowledgment == b"\x06":
            deliver_over_local_socket(bootstrap, sender, **arguments)
            assert bootstrap.exchange(future.result(timeout=3)) is not None
        else:
            with pytest.raises(RuntimeError, match="Private bootstrap delivery failed"):
                deliver_over_local_socket(bootstrap, sender, **arguments)
            assert bootstrap.exchange(future.result(timeout=3)) is None
        assert sender.gettimeout() is None


def test_wrong_peer_receives_no_challenge():
    bootstrap = LocalBootstrap(SessionStore(), "owner")
    sender, receiver = socket.socketpair()
    with sender, receiver:
        with pytest.raises(PermissionError, match="Unexpected local peer"):
            deliver_over_local_socket(
                bootstrap, sender, expected_pid=os.getpid(), expected_uid=os.getuid() + 1
            )
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            receiver.recv(1)


def test_missing_acknowledgment_times_out_and_revokes():
    bootstrap = LocalBootstrap(SessionStore(), "owner")
    sender, receiver = socket.socketpair()
    with sender, receiver:
        with pytest.raises(RuntimeError, match="Private bootstrap delivery failed"):
            deliver_over_local_socket(
                bootstrap,
                sender,
                expected_pid=os.getpid(),
                expected_uid=os.getuid(),
                timeout_seconds=0.05,
            )
        receiver.settimeout(1)
        with receiver.makefile("rb") as stream:
            token = stream.readline(129).strip().decode("ascii")
        assert bootstrap.exchange(token) is None
        assert sender.gettimeout() is None


@pytest.mark.parametrize("correct_pid", [True, False])
def test_connected_child_process_identity(tmp_path, correct_pid):
    """Verify kernel credentials for a separately connected child, not a socketpair."""
    bootstrap = LocalBootstrap(SessionStore(), "owner")
    socket_path = str(tmp_path / "handoff.sock")
    child_code = """
import socket
import sys

with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
    channel.settimeout(5)
    channel.connect(sys.argv[1])
    with channel.makefile("rb") as stream:
        token = stream.readline(129)
        if token:
            channel.sendall(b"\\x06")
            assert stream.read(1) == b"\\x01"
"""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(socket_path)
        listener.listen(1)
        listener.settimeout(5)
        with subprocess.Popen([sys.executable, "-c", child_code, socket_path]) as child:
            try:
                sender, _ = listener.accept()
                with sender:
                    expected_pid = child.pid if correct_pid else os.getpid()
                    if correct_pid:
                        deliver_over_local_socket(
                            bootstrap, sender, expected_pid=expected_pid,
                            expected_uid=os.getuid(),
                        )
                    else:
                        with pytest.raises(PermissionError, match="Unexpected local peer"):
                            deliver_over_local_socket(
                                bootstrap, sender, expected_pid=expected_pid,
                                expected_uid=os.getuid(),
                            )
                assert child.wait(timeout=5) == 0
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)


def test_expired_challenge_never_signals_ready():
    """Expire the pending token deterministically before acknowledging it."""
    current_time = [0.0]
    bootstrap = LocalBootstrap(
        SessionStore(), "owner", lifetime_seconds=1, clock=lambda: current_time[0]
    )
    sender, receiver = socket.socketpair()
    with sender, receiver, ThreadPoolExecutor(max_workers=1) as executor:
        receiver.settimeout(2)

        def receive():
            with receiver.makefile("rb") as stream:
                token = stream.readline(129).strip().decode("ascii")
                current_time[0] = 1.0
                receiver.sendall(b"\x06")
                return token

        future = executor.submit(receive)
        with pytest.raises(RuntimeError, match="Private bootstrap delivery failed"):
            deliver_over_local_socket(
                bootstrap, sender, expected_pid=os.getpid(), expected_uid=os.getuid()
            )
        assert bootstrap.exchange(future.result(timeout=3)) is None
        receiver.setblocking(False)
        with pytest.raises(BlockingIOError):
            receiver.recv(1)


def test_ready_write_failure_revokes_challenge():
    """A peer that shuts down its read side cannot receive readiness."""
    bootstrap = LocalBootstrap(SessionStore(), "owner")
    sender, receiver = socket.socketpair()
    with sender, receiver, ThreadPoolExecutor(max_workers=1) as executor:
        receiver.settimeout(2)

        def receive():
            with receiver.makefile("rb") as stream:
                token = stream.readline(129).strip().decode("ascii")
                receiver.shutdown(socket.SHUT_RD)
                receiver.sendall(b"\x06")
                return token

        future = executor.submit(receive)
        with pytest.raises(RuntimeError, match="Private bootstrap delivery failed"):
            deliver_over_local_socket(
                bootstrap, sender, expected_pid=os.getpid(), expected_uid=os.getuid()
            )
        assert bootstrap.exchange(future.result(timeout=3)) is None
        assert sender.gettimeout() is None


def test_authenticated_receiver_round_trip():
    bootstrap = LocalBootstrap(SessionStore(), "owner")
    sender, receiver = socket.socketpair()
    identity = {"expected_pid": os.getpid(), "expected_uid": os.getuid()}
    with sender, receiver, ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(receive_over_local_socket, receiver, **identity)
        deliver_over_local_socket(bootstrap, sender, **identity)
        assert bootstrap.exchange(future.result(timeout=3)) is not None
        assert receiver.gettimeout() is None


@pytest.mark.parametrize("frame", [b"A" * 44, b"!" * 43 + b"\n", b"A" * 12])
def test_receiver_rejects_invalid_frame_without_ack(frame):
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(frame)
        sender.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError, match="private channel frame"):
            receive_over_local_socket(
                receiver, expected_pid=os.getpid(), expected_uid=os.getuid()
            )
        sender.setblocking(False)
        with pytest.raises(BlockingIOError):
            sender.recv(1)
        assert receiver.gettimeout() is None


@pytest.mark.parametrize("ready", [b"", b"\x15"])
def test_receiver_requires_ready(ready):
    sender, receiver = socket.socketpair()
    with sender, receiver:
        sender.sendall(b"A" * 43 + b"\n" + ready)
        sender.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError, match="readiness missing"):
            receive_over_local_socket(
                receiver, expected_pid=os.getpid(), expected_uid=os.getuid()
            )
        assert sender.recv(1) == b"\x06"


def test_receiver_rejects_wrong_identity():
    sender, receiver = socket.socketpair()
    with sender, receiver:
        with pytest.raises(PermissionError, match="Unexpected local peer"):
            receive_over_local_socket(
                receiver, expected_pid=os.getpid(), expected_uid=os.getuid() + 1
            )


def test_receiver_timeout_restores_configuration():
    sender, receiver = socket.socketpair()
    with sender, receiver:
        receiver.settimeout(1)
        with pytest.raises(TimeoutError):
            receive_over_local_socket(
                receiver, expected_pid=os.getpid(), expected_uid=os.getuid(),
                timeout_seconds=0.05,
            )
        assert receiver.gettimeout() == 1
