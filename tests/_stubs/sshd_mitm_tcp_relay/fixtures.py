"""Fixtures for a TCP relay in front of sshd that can withhold its replies."""

import contextlib
import logging
import pathlib
import types as _tps
import typing as _t
from functools import partial

import pytest
from _service_utils import ensure_ssh_session_connected

from pylibsshext.session import Session

from .types import HostPort


LIBSSH_LOGGER_NAME = 'ansible-pylibssh'
# NOTE: libssh logs this at debug level once it has processed sshd's
# NOTE: reply to a `SSH_MSG_CHANNEL_OPEN`.
CHANNEL_OPEN_CONFIRMED_LOG_MSG = 'Received SSH2_MSG_CHANNEL_OPEN_CONFIRMATION'
# NOTE: Lowest possible timeout_usec is 1000 because timeout_usec / 1000
# NOTE: must be > 0, otherwise libssh sets timeout to 10000.
SMALLEST_TIMEOUT_USEC = 1000


@pytest.fixture
def sshd_replies_paused_file(tmp_path: pathlib.Path) -> pathlib.Path:
    """Locate a sentinel file that pauses the sshd replies in ``sshd_relay``.

    :param tmp_path: Temporary directory to hold the sentinel file.
    :returns: Path that stops forwarding the sshd replies once it exists.
    """
    return tmp_path / 'sshd-replies-paused'


def _pause_sshd_replies_on_channel_open(
    log_record: logging.LogRecord,
    *,
    ssh_session: Session,
    replies_paused_file: pathlib.Path,
) -> bool:
    """Pause the sshd replies once libssh logs a confirmed channel open.

    :param log_record: A log record emitted by libssh.
    :param ssh_session: Session whose timeout to shorten when pausing.
    :param replies_paused_file: Sentinel file pausing the sshd replies.
    :returns: Always :data:`True`, so that the record is still emitted.
    """
    if CHANNEL_OPEN_CONFIRMED_LOG_MSG in log_record.getMessage():
        ssh_session.set_ssh_options('timeout_usec', SMALLEST_TIMEOUT_USEC)
        replies_paused_file.touch()
    return True


@contextlib.contextmanager
def _sshd_replies_paused_on_channel_open(
    ssh_session: Session,
    *,
    caplog: pytest.LogCaptureFixture,
    replies_paused_file: pathlib.Path,
) -> _t.Generator[None, None, None]:
    """Pause the sshd replies once the next channel open gets confirmed.

    :param ssh_session: Session whose timeout to shorten when pausing.
    :param caplog: Log capturing fixture making libssh debug logs emitted.
    :param replies_paused_file: Sentinel file pausing the sshd replies.
    :yields: Control while the trigger is armed.
    """
    caplog.set_level(logging.DEBUG, logger=LIBSSH_LOGGER_NAME)
    libssh_logger = logging.getLogger(LIBSSH_LOGGER_NAME)
    channel_open_filter = partial(
        _pause_sshd_replies_on_channel_open,
        ssh_session=ssh_session,
        replies_paused_file=replies_paused_file,
    )
    libssh_logger.addFilter(channel_open_filter)
    try:
        yield
    finally:
        libssh_logger.removeFilter(channel_open_filter)


@pytest.fixture
def sshd_replies_paused_on_channel_open(
    caplog: pytest.LogCaptureFixture,
    sshd_replies_paused_file: pathlib.Path,
) -> _t.Callable[[Session], contextlib.AbstractContextManager[None]]:
    """Provide a trigger pausing the sshd replies once a channel opens.

    The returned context manager watches the libssh log stream and, on
    the first confirmed channel open, shortens the session timeout and
    pauses the sshd replies in ``sshd_relay``. Any request sent on that
    channel afterwards times out.

    :param caplog: Log capturing fixture making libssh debug logs emitted.
    :param sshd_replies_paused_file: Sentinel file pausing the replies.
    :returns: Function taking a session and returning the trigger.
    """
    return partial(
        _sshd_replies_paused_on_channel_open,
        caplog=caplog,
        replies_paused_file=sshd_replies_paused_file,
    )


@pytest.fixture(scope='session')
def sshd_mitm_tcp_relay_backend() -> _tps.ModuleType:
    """Import the relay backend, skipping when its dependencies are missing.

    :returns: The ``_stubs.sshd_mitm_tcp_relay.proxy_py`` module.
    """
    # NOTE: `proxy.py` is optional so that downstream packagers, who
    # NOTE: often lack it, can still run the rest of the test suite.
    relay_backend = pytest.importorskip('_stubs.sshd_mitm_tcp_relay.proxy_py')
    assert isinstance(relay_backend, _tps.ModuleType)
    return relay_backend


@pytest.fixture
def sshd_relay(
    sshd_mitm_tcp_relay_backend: _tps.ModuleType,
    sshd_addr: HostPort,
    sshd_replies_paused_file: pathlib.Path,
) -> _t.Iterator[HostPort]:
    """Spawn a TCP relay in front of sshd that can withhold its replies.

    :param sshd_mitm_tcp_relay_backend: The relay backend module.
    :param sshd_addr: Hostname and port tuple of the sshd to relay to.
    :param sshd_replies_paused_file: Sentinel file pausing the replies.
    :yields: Hostname and port tuple of the relay.
    """
    with sshd_mitm_tcp_relay_backend.run_sshd_relay(
        sshd_addr,
        sshd_replies_paused_file,
    ) as relay_addr:
        yield relay_addr


@pytest.fixture
def ssh_session_connect_via_relay(
    sshd_relay: HostPort,
    ssh_clientkey_path: pathlib.Path,
) -> _t.Callable[[Session], None]:
    """
    Authenticate existing session object against SSHD through a relay.

    It returns a function that takes session as parameter.

    :param sshd_relay: Hostname and port tuple of the relay.
    :param ssh_clientkey_path: Path to the client private key.
    :returns: Function that will connect the session.
    """
    return partial(
        ensure_ssh_session_connected,
        sshd_addr=sshd_relay,
        ssh_clientkey_path=ssh_clientkey_path,
    )
