"""Tests for the sshd fixture cleaning up after sshd never gets ready."""

from __future__ import annotations

import socket
import typing as _t

import pytest


if _t.TYPE_CHECKING:
    import pathlib


_LOCALHOST = '127.0.0.1'


@pytest.fixture
def sshd_addr(sshd_daemon_addr: tuple[str, int]) -> tuple[str, int]:
    """Run sshd as a daemon, the only mode that awaits its readiness.

    :param sshd_daemon_addr: Address of sshd running as a daemon.
    :returns: SSHD host/port address.
    """
    return sshd_daemon_addr


@pytest.fixture
def ssh_authorized_keys_path(sshd_path: pathlib.Path) -> pathlib.Path:
    """Provide an empty authorized_keys, so that the client never logs in.

    :param sshd_path: Temporary directory for sshd.
    :returns: `authorized_keys` file path.
    """
    authorized_keys_path = sshd_path / 'authorized_keys'
    authorized_keys_path.touch()
    return authorized_keys_path


@pytest.fixture
def sshd_port_num_candidates(free_port_num: int) -> _t.Iterator[int]:
    """Offer sshd a single known free port.

    :param free_port_num: An unoccupied port number.
    :returns: Port numbers holding only the known one.
    """
    return iter((free_port_num,))


def test_sshd_addr_stops_sshd_on_timeout(
    *,
    free_port_num: int,
    request: pytest.FixtureRequest,
) -> None:
    """Check that the sshd fixture stops sshd once waiting for it times out."""
    timeout_msg = '^Timed out waiting for a successful connection$'
    with pytest.raises(TimeoutError, match=timeout_msg):
        request.getfixturevalue('sshd_addr')

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(
            (_LOCALHOST, free_port_num),
            timeout=1,
        ).close()
