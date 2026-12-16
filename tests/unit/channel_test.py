# flake8: noqa: WPS201
"""Tests suite for channel."""

import contextlib
import gc
import hashlib
import os
import pathlib
import resource
import shlex
import signal
import subprocess
import sys
import time
import typing as _t

import pytest

from pylibsshext.channel import Channel
from pylibsshext.errors import LibsshChannelEOFError, LibsshChannelException
from pylibsshext.session import Session


COMMAND_TIMEOUT = 30
POLL_EXIT_CODE_TIMEOUT = 5
POLL_TIMEOUT = 5000
# Lowest possible timeout_usec is 1000 because timeout_usec / 1000 must be > 0,
# otherwise libssh sets timeout to 10000
SMALL_TIMEOUT_USEC = 1000
LARGE_TIMEOUT_SEC = 10
OUTPUT_DELAY_SEC = 1
LARGE_OUTPUT_LEN = 4 * 1024 * 1024
IDLE_COMMAND_SEC = 2
IDLE_CPU_TIME_TOLERANCE_SEC = 0.05
POLL_FAILURE_CHILD_ENV = 'PYLIBSSH_POLL_FAILURE_CHILD'
POLL_FAILURE_TEST_TIMEOUT_SEC = 20


def _children_cpu_time() -> float:
    """Return the accumulated CPU time of reaped child processes."""
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def _shake_command(seed: bytes, output_len: int) -> str:
    """Build a command that emits deterministic pseudorandom test data."""
    script = (
        'import hashlib, sys; '
        f'sys.stdout.buffer.write(hashlib.shake_256({seed!r}).digest({output_len}))'
    )
    return f'{shlex.quote(sys.executable)} -c {shlex.quote(script)}'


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


class _PausingSession(Session):  # type: ignore[misc]  # Cython class untyped
    """Pause relay replies after exec callbacks are registered."""

    def __init__(self, pause_file: pathlib.Path) -> None:
        super().__init__()
        self._pause_file = pause_file

    def push_callback(self, callback: object) -> None:
        super().push_callback(callback)
        self.set_ssh_options('timeout_usec', SMALL_TIMEOUT_USEC)
        self._pause_file.touch()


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
    ssh_session.set_ssh_options('timeout_usec', SMALL_TIMEOUT_USEC)
    error_msg = '^Failed to open_session'
    with pytest.raises(LibsshChannelException, match=error_msg):
        ssh_session.new_channel()
    ssh_session.close()


def test_exec_command_open_session_failure(
    sshd_replies_paused_file: pathlib.Path,
    ssh_session_connect_via_relay: _t.Callable[[Session], None],
) -> None:
    """Free the temporary command channel when opening its SSH session fails."""
    ssh_session = Session()
    ssh_session_connect_via_relay(ssh_session)
    ssh_channel = ssh_session.new_channel()
    try:
        sshd_replies_paused_file.touch()
        ssh_session.set_ssh_options('timeout_usec', SMALL_TIMEOUT_USEC)
        error_msg = '^Failed to open_session'
        with pytest.raises(LibsshChannelException, match=error_msg):
            ssh_channel.exec_command('echo -n Fail')
    finally:
        sshd_replies_paused_file.unlink(missing_ok=True)
        ssh_channel.close()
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
    ssh_session.set_ssh_options('timeout_usec', SMALL_TIMEOUT_USEC)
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
    ssh_session_via_relay.set_ssh_options('timeout_usec', SMALL_TIMEOUT_USEC)
    sshd_replies_paused_file.touch()
    with pytest.raises(UnicodeEncodeError):
        ssh_channel_via_relay.exec_command('\ud800')


def test_exec_command_request_exec_failure(
    sshd_replies_paused_file: pathlib.Path,
    ssh_session_connect_via_relay: _t.Callable[[Session], None],
) -> None:
    """Raise when the server does not reply to the exec request in time."""
    session = _PausingSession(sshd_replies_paused_file)
    ssh_session_connect_via_relay(session)
    channel = session.new_channel()
    error_msg = r'^Failed to execute command \[echo -n Fail\]: \[-?\d+\]'
    with pytest.raises(LibsshChannelException, match=error_msg):
        channel.exec_command('echo -n Fail')
    channel.close()
    session.close()


@pytest.mark.parametrize(
    'output_len',
    (1, LARGE_OUTPUT_LEN),
    ids=('single-byte-output', 'multi-mebibyte-output'),
)
def test_exec_command_whole_output(
    output_len: int,
    ssh_channel: Channel,
) -> None:
    """Test that ``exec_command()`` returns the complete output streams.

    The remote command writes distinct deterministic data to both streams,
    so a lost, duplicated, reordered, or misrouted chunk changes the result.
    """
    stdout_seed = b'pylibssh-exec-stdout'
    stderr_seed = b'pylibssh-exec-stderr'
    u_cmd: subprocess.CompletedProcess[bytes] = ssh_channel.exec_command(
        f'{_shake_command(stdout_seed, output_len)}; '
        f'{_shake_command(stderr_seed, output_len)} 1>&2',
    )
    assert u_cmd.returncode == 0
    assert u_cmd.stdout == hashlib.shake_256(stdout_seed).digest(output_len)
    assert u_cmd.stderr == hashlib.shake_256(stderr_seed).digest(output_len)


def test_exec_command_idle_wait(ssh_channel: Channel) -> None:
    """Compare idle-wait CPU use with a concurrent CPU-bound process.

    The CPU-bound child provides a baseline under the same scheduler and
    CPU quota, so contention does not make a busy-wait look idle.
    """
    child_cpu_before = _children_cpu_time()
    with contextlib.ExitStack() as cleanup:
        cpu_worker = subprocess.Popen(
            [sys.executable, '-c', 'while True: pass'],
        )
        cleanup.callback(cpu_worker.wait)
        cleanup.callback(cpu_worker.terminate)
        cpu_time_before = time.process_time()
        u_cmd: subprocess.CompletedProcess[bytes] = ssh_channel.exec_command(
            f'sleep {IDLE_COMMAND_SEC}',
        )
        cpu_time_spent = time.process_time() - cpu_time_before

    child_cpu_spent = _children_cpu_time() - child_cpu_before
    assert u_cmd.returncode == 0
    assert child_cpu_spent > 0
    assert cpu_time_spent < child_cpu_spent * 0.1 + IDLE_CPU_TIME_TOLERANCE_SEC


def _communicate_with_deadline(
    child: subprocess.Popen[str],
    timeout: float,
) -> tuple[bool, str]:
    """Collect child output and kill its process group if it times out."""
    try:
        output, _ = child.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        output, _ = child.communicate()
        return False, output or ''
    return True, output or ''


def test_exec_command_poll_failure(
    request: pytest.FixtureRequest,
) -> None:
    """Raise on disconnect and bound the regression case with a child deadline."""
    if os.environ.get(POLL_FAILURE_CHILD_ENV) == '1':
        ssh_channel = request.getfixturevalue('ssh_channel')
        assert isinstance(ssh_channel, Channel)
        error_msg = r'^Failed to poll channel: .*'
        assert issubclass(LibsshChannelException, BaseException)
        with pytest.raises(LibsshChannelException, match=error_msg):
            ssh_channel.exec_command('kill -KILL "$PPID"')
        return

    test_path = pathlib.Path(__file__).resolve()
    child_env = os.environ.copy()
    child_env.pop('PYTEST_ADDOPTS', None)
    child_env[POLL_FAILURE_CHILD_ENV] = '1'
    child = subprocess.Popen(
        [
            sys.executable,
            '-m',
            'coverage',
            'run',
            '--parallel-mode',
            '-m',
            'pytest',
            '-o',
            'addopts=',
            '-q',
            f'{test_path}::test_exec_command_poll_failure',
        ],
        cwd=test_path.parents[2],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    completed, output = _communicate_with_deadline(
        child,
        timeout=POLL_FAILURE_TEST_TIMEOUT_SEC,
    )
    # This is only reached if the regression test itself hangs.
    if not completed:  # pragma: no cover
        pytest.fail(
            f'Poll-failure child exceeded its deadline: {output}',
            pytrace=False,
        )
    assert child.returncode == 0, output


def test_poll_failure_child_timeout_cleanup() -> None:
    """Kill and reap a child process group when its deadline expires."""
    child = subprocess.Popen(
        [sys.executable, '-c', 'import time; time.sleep(60)'],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    completed, _ = _communicate_with_deadline(child, timeout=0.1)
    assert not completed
    assert child.returncode is not None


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
