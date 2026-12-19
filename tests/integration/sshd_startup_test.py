"""Tests for the sshd fixture recovering from its port getting taken."""

from __future__ import annotations

import itertools
import socket
import typing as _t

import pytest
from _service_utils import ServiceExitedError


if _t.TYPE_CHECKING:
    from pylibsshext.session import Session


@pytest.fixture
def sshd_addr(sshd_daemon_addr: tuple[str, int]) -> tuple[str, int]:
    """Run sshd as a daemon, the only mode in which it binds a port itself.

    :param sshd_daemon_addr: Address of sshd running as a daemon.
    :returns: SSHD host/port address.
    """
    return sshd_daemon_addr


@pytest.fixture
def busy_port_num() -> _t.Iterator[int]:
    """Occupy a port with a listening socket.

    :yields: The occupied port number.
    """
    with socket.socket(socket.AF_INET) as busy_sock:
        busy_sock.bind(('127.0.0.1', 0))
        busy_sock.listen()
        yield busy_sock.getsockname()[1]


@pytest.fixture
def sshd_port_num_candidates(
    request: pytest.FixtureRequest,
    sshd_port_num_candidates: _t.Iterator[int],
    busy_port_num: int,
) -> _t.Iterator[int]:
    """Offer sshd a busy port first, then up to the requested free ports.

    :param request: Request holding the free port limit, ``None`` for all.
    :param sshd_port_num_candidates: Free port numbers to fall back to.
    :param busy_port_num: The occupied port number.
    :returns: Port numbers, starting with the occupied one.
    """
    return itertools.chain(
        (busy_port_num,),
        itertools.islice(sshd_port_num_candidates, request.param),
    )


@pytest.mark.parametrize(
    'sshd_port_num_candidates',
    (None,),
    ids=('busy-then-free',),
    indirect=True,
)
def test_sshd_addr_skips_busy_port(
    *,
    busy_port_num: int,
    sshd_addr: tuple[str, int],
    ssh_client_session: Session,
) -> None:
    """Check that sshd moves on to a free port when its first one is taken."""
    assert sshd_addr[1] != busy_port_num
    assert ssh_client_session.is_connected


@pytest.mark.parametrize(
    'sshd_port_num_candidates',
    (0,),
    ids=('busy-only',),
    indirect=True,
)
@pytest.mark.usefixtures('sshd_port_num_candidates')
def test_sshd_addr_gives_up_on_busy_ports(
    *,
    request: pytest.FixtureRequest,
) -> None:
    """Check that the sshd fixture fails once sshd can't bind any port."""
    exit_msg = (
        r'^Service at 127\.0\.0\.1:\d+ exited with code 255 '
        r'before accepting connections$'
    )
    with pytest.raises(ServiceExitedError, match=exit_msg):
        request.getfixturevalue('sshd_addr')
