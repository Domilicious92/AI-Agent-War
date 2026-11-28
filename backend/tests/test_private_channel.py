"""Regression tests for the Linux private bootstrap transport."""

import os
import socket
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.local_bootstrap import LocalBootstrap
from app.private_channel import deliver_over_local_socket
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
