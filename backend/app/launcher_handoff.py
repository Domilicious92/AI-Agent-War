"""Trusted launcher handoff through an explicitly supplied private channel."""

from collections.abc import Callable

from app.local_bootstrap import LocalBootstrap


def deliver_bootstrap_challenge(
    bootstrap: LocalBootstrap,
    private_delivery: Callable[[str], None],
    *,
    notify_ready: Callable[[], None] | None = None,
) -> None:
    """Deliver a challenge without returning it or writing it to logs.

    The caller must establish a private, authenticated local channel first.
    This adapter does not establish or verify the transport itself.
    """
    token = bootstrap.prepare()
    completed = False
    try:
        private_delivery(token)
        if bootstrap.activate(token):
            if notify_ready is not None:
                notify_ready()
            completed = True
    except Exception:  # noqa: BLE001 - transport failures must revoke the challenge.
        # Do not log transport exceptions: their messages may contain the token.
        completed = False
    finally:
        # Also revoke on process interruption, without affecting a newer challenge.
        if not completed:
            bootstrap.invalidate_token(token)
    if not completed:
        # Raise outside the handler to avoid retaining the transport exception.
        raise RuntimeError("Private bootstrap delivery failed")
