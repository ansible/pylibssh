"""An inetd-like server spawning ``sshd -i`` per accepted connection."""

from __future__ import annotations

import contextlib
import multiprocessing
import select
import socket
import subprocess
import typing as _t


if _t.TYPE_CHECKING:
    from multiprocessing.synchronize import Event


_ACCEPT_POLL_INTERVAL_SECONDS = 0.05


def _stop_sshd_procs(sshd_procs: list[subprocess.Popen[bytes]]) -> None:
    """Stop the sshd processes that still serve their connections.

    :param sshd_procs: The sshd processes spawned so far.
    """
    for sshd_proc in sshd_procs:
        sshd_proc.terminate()
    for sshd_proc in sshd_procs:
        sshd_proc.wait()


def serve_sshd_inetd(
    listening_sock: socket.socket,
    sshd_cmd: tuple[str, ...],
    stop_event: Event,
) -> None:
    """Spawn ``sshd -i`` for each connection accepted until asked to stop.

    :param listening_sock: A bound socket that is already listening.
    :param sshd_cmd: The sshd command, short of the inetd mode flag.
    :param stop_event: An event that stops serving once set.
    """
    sshd_procs: list[subprocess.Popen[bytes]] = []
    with contextlib.ExitStack() as cleanup_stack:
        cleanup_stack.callback(_stop_sshd_procs, sshd_procs)
        # NOTE: Waiting for connections with a timeout lets the loop
        # NOTE: notice the stop event, so that the process returns
        # NOTE: normally and saves its coverage data.
        while not stop_event.is_set():
            for sshd_proc in sshd_procs:
                sshd_proc.poll()  # reap the finished ones
            ready_socks, _writables, _errored = select.select(
                (listening_sock,),
                (),
                (),
                _ACCEPT_POLL_INTERVAL_SECONDS,
            )
            if not ready_socks:
                continue
            conn, _peer_addr = listening_sock.accept()
            with conn:
                sshd_procs.append(
                    subprocess.Popen(
                        (*sshd_cmd, '-i'),
                        stdin=conn.fileno(),
                        stdout=conn.fileno(),
                    ),
                )


@contextlib.contextmanager
def sshd_inetd_serving(
    sshd_cmd: tuple[str, ...],
) -> _t.Generator[tuple[str, int], None, None]:
    """Serve sshd in inetd mode on an ephemeral port bound upfront.

    :param sshd_cmd: The sshd command, short of the inetd mode flag.
    :yields: SSHD host/port address.
    """
    # NOTE: The port is bound before anything connects, and the kernel
    # NOTE: queues the connections until they get accepted. So no other
    # NOTE: process can take the port, and there's no readiness to await.
    # NOTE: The acceptor runs in a separate process because the Cython
    # NOTE: modules hold the GIL while blocking in libssh, which would
    # NOTE: starve an acceptor thread.
    with contextlib.ExitStack() as cleanup_stack:
        listening_sock = cleanup_stack.enter_context(socket.socket())
        listening_sock.bind(('127.0.0.1', 0))
        listening_sock.listen()
        stop_event = multiprocessing.Event()
        acceptor_proc = multiprocessing.Process(
            target=serve_sshd_inetd,
            args=(listening_sock, sshd_cmd, stop_event),
        )
        acceptor_proc.start()
        cleanup_stack.callback(acceptor_proc.join)
        cleanup_stack.callback(stop_event.set)
        hostname, port_num = listening_sock.getsockname()
        yield hostname, port_num
