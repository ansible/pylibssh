"""Tests suite for channel."""

import contextlib
import gc
import pathlib
import shlex
import signal
import sys
import time
import typing as _t

import pytest

from pylibsshext.channel import Channel, ChannelCallback
from pylibsshext.errors import LibsshChannelEOFError, LibsshChannelException
from pylibsshext.session import Session


COMMAND_TIMEOUT = 30
POLL_EXIT_CODE_TIMEOUT = 5
POLL_TIMEOUT = 5000
# Lowest possible timeout_usec is 1000 because timeout_usec / 1000 must be > 0,
# otherwise libssh sets timeout to 10000
SMALL_TIMEOUT_USEC = 1000
TIMEOUT_USEC_OPT = 'timeout_usec'
LARGE_TIMEOUT_SEC = 10
OUTPUT_DELAY_SEC = 1


@pytest.fixture
def ssh_channel(ssh_client_session: Session) -> _t.Iterator[Channel]:
    """Initialize a channel and tear it down after testing.

    :param ssh_client_session: A pre-authenticated SSH session.
    :type ssh_client_session: pylibsshext.session.Session

    :yields: A libssh channel instance.
    :ytype: pylibsshext.channel.Channel
    """
    chan = ssh_client_session.new_channel()
    try:  # noqa: WPS501
        yield chan
    finally:
        chan.close()


def test_open_session_small_timeout(
    sshd_replies_paused_file: pathlib.Path,
    ssh_session_connect_via_relay: _t.Callable[[Session], None],
) -> None:
    """Test opening a new channel with a small timeout value.

    This generates an exception from ``ssh_channel_open_session()``
    returning ``SSH_AGAIN`` with the ``usec`` timeout and default
    ``open_session_retries`` value of ``0``.
    """
    ssh_session = Session()
    ssh_session_connect_via_relay(ssh_session)
    # NOTE: An idle local sshd may answer within the timeout, so its
    # NOTE: replies are withheld to make the outcome deterministic.
    sshd_replies_paused_file.touch()
    ssh_session.set_ssh_options(TIMEOUT_USEC_OPT, SMALL_TIMEOUT_USEC)
    error_msg = '^Failed to open_session'
    with pytest.raises(LibsshChannelException, match=error_msg):
        ssh_session.new_channel()
    ssh_session.close()


def test_open_session_large_timeout(
    ssh_session_connect: _t.Callable[[Session], None],
) -> None:
    """Test opening a new channel with a large timeout value."""
    ssh_session = Session()
    ssh_session_connect(ssh_session)
    ssh_session.set_ssh_options('timeout', LARGE_TIMEOUT_SEC)
    ssh_channel = ssh_session.new_channel()
    ssh_channel.close()
    ssh_session.close()


def test_open_session_small_timeout_with_retries(
    ssh_session_connect_retries: _t.Callable[[Session], None],
) -> None:
    """Test with a small timeout value and retries set."""
    ssh_session = Session()
    ssh_session_connect_retries(ssh_session)
    ssh_session.set_ssh_options(TIMEOUT_USEC_OPT, SMALL_TIMEOUT_USEC)
    ssh_channel = ssh_session.new_channel()
    ssh_channel.close()
    ssh_session.close()


def exec_second_command(ssh_channel: Channel) -> None:
    """Check the standard output of ``exec_command()`` as a string."""
    u_cmd = ssh_channel.exec_command('echo -n Hello Again')
    assert u_cmd.returncode == 0
    assert u_cmd.stderr.decode() == ''
    assert u_cmd.stdout.decode() == 'Hello Again'


def test_exec_command(ssh_channel: Channel) -> None:
    """Test getting the output of a remotely executed command."""
    u_cmd = ssh_channel.exec_command('echo -n Hello World')
    assert u_cmd.returncode == 0
    assert u_cmd.stderr.decode() == ''
    assert u_cmd.stdout.decode() == 'Hello World'
    # Test that repeated calls to exec_command do not segfault.

    # NOTE: Call `exec_command()` once again from another function to
    # NOTE: force it to happen in another place of the call stack,
    # NOTE: making sure that the context is different from one in this
    # NOTE: this test function. The resulting call stack will end up
    # NOTE: being more random.
    exec_second_command(ssh_channel)


def test_exec_command_stderr(ssh_channel: Channel) -> None:
    """Test getting the stderr of a remotely executed command."""
    u_cmd = ssh_channel.exec_command('echo -n Hello World 1>&2')
    assert u_cmd.returncode == 0
    assert u_cmd.stderr.decode() == 'Hello World'
    assert u_cmd.stdout.decode() == ''


def test_exec_command_invalid_type(ssh_channel: Channel) -> None:
    """Test that exec_command with invalid command type raises upfront."""
    error_msg = (
        r"^Argument 'command' has incorrect type \(expected str, got bytes\)$"
    )
    with pytest.raises(TypeError, match=error_msg):
        ssh_channel.exec_command(b'ls')
    exec_second_command(ssh_channel)


def test_exec_command_unencodable_string(
    sshd_replies_paused_file: pathlib.Path,
    ssh_session_via_relay: Session,
    ssh_channel_via_relay: Channel,
) -> None:
    """Test that an unencodable command raises UnicodeEncodeError upfront."""
    ssh_session_via_relay.set_ssh_options(TIMEOUT_USEC_OPT, SMALL_TIMEOUT_USEC)
    sshd_replies_paused_file.touch()
    with pytest.raises(UnicodeEncodeError):
        ssh_channel_via_relay.exec_command('\ud800')


@pytest.fixture
def ssh_channel_unanswered(
    sshd_replies_paused_file: pathlib.Path,
    ssh_session_via_relay: Session,
    ssh_channel_via_relay: Channel,
) -> Channel:
    """Withhold the sshd replies from an open channel, timing out quickly.

    :param sshd_replies_paused_file: Sentinel file pausing the replies.
    :param ssh_session_via_relay: An SSH session connected through the relay.
    :param ssh_channel_via_relay: A channel open on the relayed session.
    :returns: The channel, with any further sshd replies withheld.
    """
    ssh_session_via_relay.set_ssh_options(TIMEOUT_USEC_OPT, SMALL_TIMEOUT_USEC)
    sshd_replies_paused_file.touch()
    return ssh_channel_via_relay


def test_exec_command_open_session_failure(
    ssh_channel_unanswered: Channel,
) -> None:
    """Test that failing to open the command channel raises upfront."""
    error_msg = r'^Failed to open_session: \[-?\d+\]$'
    with pytest.raises(LibsshChannelException, match=error_msg):
        ssh_channel_unanswered.exec_command('echo -n Fail')


def test_failed_exec_command_spares_channel(
    ssh_channel_unanswered: Channel,
) -> None:
    """Test that failing to open the command channel spares this one."""
    error_msg = r'^Failed to open_session: \[-?\d+\]$'
    with pytest.raises(LibsshChannelException, match=error_msg):
        ssh_channel_unanswered.exec_command('echo -n Fail')
    assert not ssh_channel_unanswered.is_eof


def test_exec_command_request_exec_failure(
    sshd_replies_paused_on_channel_open: _t.Callable[
        [Session],
        contextlib.AbstractContextManager[None],
    ],
    ssh_session_via_relay: Session,
    ssh_channel_via_relay: Channel,
) -> None:
    """Test that a timeout/failure during request_exec raises LibsshChannelException."""
    error_msg = r'^Failed to execute command \[echo -n Fail\]: \[-?\d+\]'
    with sshd_replies_paused_on_channel_open(ssh_session_via_relay):
        with pytest.raises(LibsshChannelException, match=error_msg):
            ssh_channel_via_relay.exec_command('echo -n Fail')


def test_exec_command_no_leak(
    ssh_client_session: Session,
    ssh_channel: Channel,
) -> None:
    """Test that CompletedProcess is detached from session callbacks."""
    res = ssh_channel.exec_command('echo -n LeakTest')
    assert res.stdout == b'LeakTest'
    assert ssh_client_session._channel_callbacks
    for cb in ssh_client_session._channel_callbacks:
        assert cb._userdata is None


def test_channel_callback_null_userdata(ssh_channel: Channel) -> None:
    """Test that incoming data with null userdata is safely discarded."""
    cb = ChannelCallback()
    ssh_channel.set_channel_callbacks(cb)
    ssh_channel.request_exec('echo -n Dropped')
    while not ssh_channel.is_eof:
        ssh_channel.poll(timeout=POLL_TIMEOUT)


def test_set_channel_callbacks_closed_channel(ssh_channel: Channel) -> None:
    """Test that setting channel callbacks on a closed channel raises."""
    cb = ChannelCallback()
    ssh_channel.close()
    error_msg = r'^Failed to set channel callbacks: \[-1\]'
    with pytest.raises(LibsshChannelException, match=error_msg):
        ssh_channel.set_channel_callbacks(cb)
    assert cb not in ssh_channel._session._channel_callbacks


def test_double_close(ssh_channel: Channel) -> None:
    """Test that closing the channel multiple times doesn't explode."""
    for _ in range(3):  # noqa: WPS122
        ssh_channel.close()


def test_channel_exit_status(ssh_channel: Channel) -> None:
    """Test retrieving a channel exit status upon close."""
    ssh_channel.close()
    assert ssh_channel.get_channel_exit_status() == -1


def test_read_bulk_response(ssh_client_session: Session) -> None:
    """Test getting the output of a remotely executed command."""
    ssh_shell = ssh_client_session.invoke_shell()
    ssh_shell.sendall(b'echo -n Hello World')
    response = b''
    timeout = 2
    while b'Hello World' not in response:
        response += ssh_shell.read_bulk_response()
        time.sleep(timeout)
        timeout += 2
        if timeout == COMMAND_TIMEOUT:
            break

    assert b'Hello World' in response


def _read_bulk_until_deadline(channel: Channel, timeout: float) -> bytes:
    """Keep calling ``read_bulk_response()`` until the timeout expires.

    :param channel: The channel to read from.
    :type channel: pylibsshext.channel.Channel
    :param timeout: How long to keep reading, in seconds.
    :type timeout: float

    :returns: Everything that was read.
    :rtype: bytes
    """
    response = b''
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        response += channel.read_bulk_response()
    return response


def test_read_bulk_response_eof(ssh_channel: Channel) -> None:
    """Test that reading from a channel closed by the remote side raises.

    Once all buffered output has been returned and the peer has sent EOF,
    ``read_bulk_response()`` must not keep returning ``b''``, which is
    indistinguishable from "no data pending yet".
    """
    error_msg = '^The channel has been closed by the remote side$'
    ssh_channel.request_exec('echo -n Bye')
    ssh_channel.poll(timeout=POLL_TIMEOUT)
    assert ssh_channel.read_bulk_response() == b'Bye'
    with pytest.raises(LibsshChannelEOFError, match=error_msg):
        _read_bulk_until_deadline(ssh_channel, POLL_EXIT_CODE_TIMEOUT)


@pytest.fixture
def ssh_session_via_relay(
    ssh_session_connect_via_relay: _t.Callable[[Session], None],
) -> _t.Iterator[Session]:
    """Connect a session through the sshd relay and close it after testing.

    :param ssh_session_connect_via_relay: Function connecting a session
        through the relay.

    :yields: An SSH session connected through the relay.
    :ytype: pylibsshext.session.Session
    """
    ssh_session = Session()
    ssh_session_connect_via_relay(ssh_session)
    yield ssh_session
    ssh_session.close()


@pytest.fixture
def ssh_channel_via_relay(
    ssh_session_via_relay: Session,
) -> _t.Iterator[Channel]:
    """Open a channel on the relayed session and close it after testing.

    :param ssh_session_via_relay: An SSH session connected through the relay.
    :type ssh_session_via_relay: pylibsshext.session.Session

    :yields: A libssh channel instance.
    :ytype: pylibsshext.channel.Channel
    """
    chan = ssh_session_via_relay.new_channel()
    yield chan
    chan.close()


def test_read_bulk_response_data_with_eof(
    sshd_replies_paused_file: pathlib.Path,
    ssh_channel_via_relay: Channel,
) -> None:
    """Test that output arriving together with EOF is returned before raising.

    The relay withholds the sshd replies while the command runs, so its
    output and the end of the stream reach the client at once.
    """
    ssh_channel_via_relay.request_exec(
        f'sleep {OUTPUT_DELAY_SEC}; echo -n Bye',
    )
    sshd_replies_paused_file.touch()
    time.sleep(OUTPUT_DELAY_SEC * 2)
    sshd_replies_paused_file.unlink()
    ssh_channel_via_relay.poll(timeout=POLL_TIMEOUT)

    error_msg = '^The channel has been closed by the remote side$'
    assert ssh_channel_via_relay.read_bulk_response() == b'Bye'
    with pytest.raises(LibsshChannelEOFError, match=error_msg):
        ssh_channel_via_relay.read_bulk_response()


def test_request_exec(ssh_channel: Channel) -> None:
    """Test direct call to request_exec."""
    ssh_channel.request_exec('exit 1')

    rc = -1
    while rc == -1:
        ssh_channel.poll(timeout=POLL_EXIT_CODE_TIMEOUT)
        rc = ssh_channel.get_channel_exit_status()
    assert rc == 1


def test_send_eof(ssh_channel: Channel) -> None:
    """Test send_eof correctly terminates input stream."""
    ssh_channel.request_exec('cat')
    ssh_channel.send_eof()

    rc = -1
    while rc == -1:
        ssh_channel.poll(timeout=POLL_EXIT_CODE_TIMEOUT)
        rc = ssh_channel.get_channel_exit_status()
    assert rc == 0


def test_send_signal(ssh_channel: Channel) -> None:
    """Test send_signal correctly forwards signal to the process."""
    # NOTE: sshd delivers the signal with `killpg()`. A shell trap racing
    # NOTE: a foreground child in that process group is nondeterministic
    # NOTE: on macOS, so a lone exec'd interpreter receives it instead.
    remote_script = (
        'import signal, sys, time; '
        'signal.signal(signal.SIGUSR1, lambda *_: sys.exit(1)); '
        "print('ready', flush=True); "
        f'time.sleep({COMMAND_TIMEOUT}); '
        'sys.exit(0)'
    )
    ssh_channel.request_exec(
        f'exec {shlex.quote(sys.executable)} -c {shlex.quote(remote_script)}',
    )

    # Wait until the process is ready to receive signal
    output = ''
    while not output.startswith('ready'):
        ssh_channel.poll(timeout=POLL_TIMEOUT)
        output += ssh_channel.recv().decode('utf-8')

    # Send SIGUSR1
    ssh_channel.send_signal(signal.SIGUSR1)

    rc = -1
    while rc == -1:
        ssh_channel.poll(timeout=POLL_EXIT_CODE_TIMEOUT)
        rc = ssh_channel.get_channel_exit_status()

    assert rc == 1


def test_recv_eof(ssh_channel: Channel) -> None:
    """
    Test that reading EOF does not raise error.

    SystemError: Negative size passed to PyBytes_FromStringAndSize
    """
    ssh_channel.request_exec('exit 0')
    ssh_channel.poll(timeout=POLL_TIMEOUT)
    assert ssh_channel.is_eof
    ssh_channel.recv()


def test_is_eof(ssh_channel: Channel) -> None:
    """Test that EOF-state is correctly obtained with is_eof."""
    ssh_channel.request_exec('exit 0')
    ssh_channel.poll(timeout=POLL_TIMEOUT)
    assert ssh_channel.is_eof


@pytest.fixture
def server_side_tmp_file_path(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create a new unique path that can be written."""
    return tmp_path / 'test-file.txt'


@pytest.fixture
def _remote_tmp_file_data_writer(
    server_side_tmp_file_path: pathlib.Path,
    ssh_channel: Channel,
) -> None:
    """Run a server-side process writing network-received bytes to disk."""
    ssh_channel.request_exec(f'cat > {server_side_tmp_file_path}')


@pytest.mark.usefixtures('_remote_tmp_file_data_writer')
def test_write_bytes(
    server_side_tmp_file_path: pathlib.Path,
    ssh_channel: Channel,
) -> None:
    """Test that write() takes bytes correctly."""
    data_to_write = b'just pure ASCII bytes'
    ssh_channel.write(data_to_write)
    ssh_channel.send_eof()
    ssh_channel.poll(timeout=POLL_TIMEOUT)
    assert server_side_tmp_file_path.read_bytes() == data_to_write


@pytest.mark.usefixtures('_remote_tmp_file_data_writer')
def test_write_utf8_str(ssh_channel: Channel) -> None:
    """Test that write() rejects non-bytes."""
    data_to_write = '∮ E⋅da = Q,  n → ∞, ∑ f(i)'
    error_msg = (
        r"^Argument 'data' has incorrect type \(expected bytes, got str\)$"
    )
    with pytest.raises(TypeError, match=error_msg):
        ssh_channel.write(data_to_write)


def test_destructor(
    ssh_session_connect: _t.Callable[[Session], None],
) -> None:
    """
    Garbage collector can destroy session before channel.

    Test that this event does not cause a segfault in channels destructor.
    """

    def _do_not_crash() -> None:  # noqa: WPS430  # required to create a garbage-collection scope
        ssh_session = Session()
        ssh_session_connect(ssh_session)
        ssh_channel = ssh_session.new_channel()  # noqa: F841  # setting a non-accessed var is needed for testing GC

    # Without fix, garbage collector first deletes session and we segfault
    # in channel destructor when trying to access low-level C session object.
    gc.disable()
    try:  # noqa: WPS229, WPS501  # we need to re-enable gc if anything happens
        gc.collect()
        _do_not_crash()
        gc.collect(0)  # the test will segfault without the fix
    finally:
        gc.enable()
