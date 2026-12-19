# pylint: disable=redefined-outer-name

"""Pytest plugins and fixtures configuration."""

import pathlib
import shutil
import socket
import subprocess
import typing as _t
from functools import partial

import pytest
from _service_utils import (
    ServiceExitedError,
    ensure_ssh_session_connected,
    wait_for_svc_ready_state,
)

from pylibsshext.session import Session

from pylibsshext import __libssh_version__


_SSHD_SPAWN_ATTEMPTS = 3
_DIR_PRIV_RW_OWNER = 0o700
_FILE_PRIV_RW_OWNER = 0o600
_TESTS_DIR_PATH = pathlib.Path(__file__).parent

# NOTE: Each test double under `_stubs/` exposes its fixtures through a
# NOTE: `fixtures.py` entry point, loaded as a local pytest plugin.
pytest_plugins = [
    '.'.join(
        stub_fixtures_path.relative_to(_TESTS_DIR_PATH).with_suffix('').parts,
    )
    for stub_fixtures_path in sorted(
        _TESTS_DIR_PATH.glob('_stubs/*/fixtures.py'),
    )
]


@pytest.fixture
def libssh_version_tuple() -> tuple[int, ...]:
    """
    Get the libssh version as a tuple of (major, minor, patch).

    This is useful for simple comparison and conditioning tests based on this value.
    """
    return tuple(map(int, (__libssh_version__.split('.'))))


def _pick_free_port_num() -> int:
    """Detect a free port number using a temporary ephemeral port.

    :returns: An unoccupied port number.
    :raises OSError: If binding the temporary ephemeral port failed.
    """
    # NOTE: It should work most of the time except for the races.
    # This technique is suboptimal because we temporary occupy the port
    # and then close the socket. So there's a small time slot between
    # us closing the port and sshd trying to listen to it when some
    # other process can intercept it. Ideally, sshd should rely on an
    # ephemeral port but it doesn't support Port=0. I tried to work
    # around this by emulating socket activation mode but
    # unsuccessfully so far.
    sock = socket.socket(socket.AF_INET)

    try:
        sock.bind(('127.0.0.1', 0))
    except socket.error:
        sock.close()
        raise

    try:  # noqa: WPS501
        return int(sock.getsockname()[1])
    finally:
        sock.close()


@pytest.fixture
def free_port_num() -> int:
    """Detect a free port number using a temporary ephemeral port.

    :returns: An unoccupied port number.
    """
    return _pick_free_port_num()


@pytest.fixture
def sshd_port_num_candidates() -> _t.Iterator[int]:
    """Provide free port numbers for sshd to try listening on, in turn.

    :returns: Port numbers, each picked only once it's requested.
    """
    # NOTE: Picking each port right before sshd gets to bind it keeps the
    # NOTE: window for another process to take it in between short.
    return (_pick_free_port_num() for _ in range(_SSHD_SPAWN_ATTEMPTS))


@pytest.fixture
def sshd_path(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create a tmp dir for sshd.

    :return: Temporary SSH dir path.
    :rtype: pathlib.Path

    # noqa: DAR101
    """
    path = tmp_path / 'sshd'
    path.mkdir()
    path.chmod(_DIR_PRIV_RW_OWNER)
    return path


@pytest.fixture
def sshd_hostkey_path(sshd_path: pathlib.Path) -> pathlib.Path:
    """Generate a key pair for SSHD.

    :return: Private key path for SSHD server.
    :rtype: pathlib.Path

    # noqa: DAR101
    """
    path = sshd_path / 'ssh_host_ecdsa_key'
    keygen_cmd = 'ssh-keygen', '-N', '', '-f', str(path), '-t', 'ecdsa'
    subprocess.check_call(keygen_cmd)
    path.chmod(_FILE_PRIV_RW_OWNER)
    return path


@pytest.fixture
def ssh_clientkey_path(sshd_path: pathlib.Path) -> pathlib.Path:
    """Generate an SSH key pair.

    :return: Private SSH key path.
    :rtype: pathlib.Path

    # noqa: DAR101
    """
    path = sshd_path / 'ssh_client_ecdsa_key'
    keygen_cmd = (
        'ssh-keygen',
        '-tecdsa',
        '-b256',
        '-Cansible-pylibssh integration tests key',
        '-N',
        '',  # empty string for no password
        f'-f{path!s}',
    )
    subprocess.check_call(keygen_cmd)
    path.chmod(_FILE_PRIV_RW_OWNER)
    return path


@pytest.fixture
def ssh_client_session(
    ssh_session_connect: _t.Callable[[Session], None],
) -> _t.Iterator[Session]:
    """Authenticate against SSHD with a private SSH key.

    :yields: Pre-authenticated SSH session.
    :ytype: pylibsshext.session.Session

    # noqa: DAR101
    """
    ssh_session = Session()
    ssh_session_connect(ssh_session)
    try:  # noqa: WPS501
        yield ssh_session
    finally:
        ssh_session.close()
        del ssh_session  # noqa: WPS420


@pytest.fixture
def ssh_session_connect_retries(
    sshd_addr: tuple[str, int],
    ssh_clientkey_path: pathlib.Path,
) -> _t.Callable[[Session], None]:
    """
    Authenticate existing session object against SSHD with a private SSH key.

    This sets ``open_session_retries=1000`` and it returns a function
    that takes session as parameter.

    :returns: Function that will connect the session.
    :rtype: Callback
    """
    return partial(
        ensure_ssh_session_connected,
        sshd_addr=sshd_addr,
        ssh_clientkey_path=ssh_clientkey_path,
        ssh_session_retries=1000,
    )


@pytest.fixture
def ssh_session_connect(
    sshd_addr: tuple[str, int],
    ssh_clientkey_path: pathlib.Path,
) -> _t.Callable[[Session], None]:
    """
    Authenticate existing session object against SSHD with a private SSH key.

    It returns a function that takes session as parameter.

    :returns: Function that will connect the session.
    :rtype: Callback
    """
    return partial(
        ensure_ssh_session_connected,
        sshd_addr=sshd_addr,
        ssh_clientkey_path=ssh_clientkey_path,
    )


@pytest.fixture
def ssh_authorized_keys_path(
    sshd_path: pathlib.Path,
    ssh_clientkey_path: pathlib.Path,
) -> pathlib.Path:
    """Populate authorized_keys.

    :return: `authorized_keys` file path.
    :rtype: pathlib.Path

    # noqa: DAR101
    """
    path = sshd_path / 'authorized_keys'
    public_key_path = ssh_clientkey_path.with_suffix('.pub')
    shutil.copyfile(str(public_key_path), str(path))
    path.chmod(_FILE_PRIV_RW_OWNER)
    return path


def _start_ready_sshd(
    *,
    sshd_cmd: tuple[str, ...],
    sshd_addr: tuple[str, int],
    clientkey_path: pathlib.Path,
) -> subprocess.Popen[bytes]:
    """Spawn sshd and wait for it to accept connections.

    :param sshd_cmd: The sshd command, short of the listening address.
    :param sshd_addr: Hostname and port tuple for sshd to listen on.
    :param clientkey_path: Path to the client private key.
    :returns: The ready sshd process.
    """
    hostname, port_num = sshd_addr
    sshd_proc = subprocess.Popen(
        (
            *sshd_cmd,
            f'-oPort={port_num!s}',  # port before addr
            f'-oListenAddress={hostname!s}',  # addr after port
        ),
    )
    try:
        wait_for_svc_ready_state(
            sshd_addr,
            clientkey_path,
            service_proc=sshd_proc,
        )
    except TimeoutError:
        # NOTE: Don't leave an sshd that never got ready running.
        sshd_proc.terminate()
        sshd_proc.wait()
        raise
    return sshd_proc


def _spawn_ready_sshd(
    *,
    sshd_cmd: tuple[str, ...],
    hostname: str,
    port_nums: _t.Iterable[int],
    clientkey_path: pathlib.Path,
) -> tuple[subprocess.Popen[bytes], int]:
    """Spawn sshd, moving on to the next port each time it exits early.

    :param sshd_cmd: The sshd command, short of the listening address.
    :param hostname: The address for sshd to listen on.
    :param port_nums: Ports for sshd to try listening on, in turn.
    :param clientkey_path: Path to the client private key.
    :returns: The ready sshd process and the port it listens on.
    :raises ServiceExitedError: If sshd exited early on every port.
    """
    sshd_exit_error = ServiceExitedError('No ports left for sshd to try')
    for port_num in port_nums:
        try:
            sshd_proc = _start_ready_sshd(
                sshd_cmd=sshd_cmd,
                sshd_addr=(hostname, port_num),
                clientkey_path=clientkey_path,
            )
        except ServiceExitedError as exit_error:
            # NOTE: Another process may take the port between it getting
            # NOTE: picked and sshd binding it. Then, sshd exits right away.
            sshd_exit_error = exit_error
            continue
        return sshd_proc, port_num
    raise sshd_exit_error


@pytest.fixture
def sshd_addr(
    sshd_port_num_candidates: _t.Iterator[int],
    ssh_authorized_keys_path: pathlib.Path,
    sshd_hostkey_path: pathlib.Path,
    sshd_path: pathlib.Path,
    ssh_clientkey_path: pathlib.Path,
) -> _t.Iterator[tuple[str, int]]:
    """Spawn an instance of sshd on a free port.

    :yields: SSHD host/port address.
    :ytype: tuple

    # noqa: DAR101
    """
    hostname = '127.0.0.1'
    sshd_cmd = (
        '/usr/sbin/sshd',
        '-D',
        '-f/dev/null',
        '-E/dev/stderr',
        '-oLogLevel=DEBUG3',
        f'-oHostKey={sshd_hostkey_path!s}',
        '-oPidFile={pid!s}'.format(pid=sshd_path / 'sshd.pid'),
        # NOTE: 'UsePAM no' is not supported on Fedora.
        # Ref: https://bugzilla.redhat.com/show_bug.cgi?id=770756#c1
        '-oUsePAM=yes',
        '-oPasswordAuthentication=no',
        '-oChallengeResponseAuthentication=no',
        '-oGSSAPIAuthentication=no',
        '-oStrictModes=no',
        '-oPermitEmptyPasswords=yes',
        '-oPermitRootLogin=yes',
        '-oHostbasedAuthentication=no',
        '-oIgnoreUserKnownHosts=yes',
        f'-oAuthorizedKeysFile={ssh_authorized_keys_path!s}',
        '-oAcceptEnv=LANG LC_*',
        '-oSubsystem=sftp internal-sftp',
    )
    proc, port_num = _spawn_ready_sshd(
        sshd_cmd=sshd_cmd,
        hostname=hostname,
        port_nums=sshd_port_num_candidates,
        clientkey_path=ssh_clientkey_path,
    )
    try:  # noqa: WPS501
        yield hostname, port_num
    finally:
        proc.terminate()
        proc.wait()
