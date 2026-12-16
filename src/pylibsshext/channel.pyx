#
# This file is part of the ansible-pylibssh library
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, see file LICENSE.rst in this
# repository.
#
import signal
import time
import typing as _t
from io import BytesIO

from libc.string cimport memset

from pylibsshext.errors cimport LibsshChannelException
from pylibsshext.errors import LibsshChannelEOFError, LibsshChannelReadFailure
from pylibsshext.session cimport get_libssh_session, get_session_retries

from subprocess import CompletedProcess


_EXEC_EOF_POLL_TIMEOUT_MSEC = 100


# Use functional syntax because class syntax fails for NamedTuple in Cython on Python 3.9.
_RawSubprocessData = _t.NamedTuple(
    "_RawSubprocessData",
    [("stdout", _t.List[bytes]), ("stderr", _t.List[bytes])],
)


cdef int _process_outputs(libssh.ssh_session session,
                          libssh.ssh_channel channel,
                          void *data,
                          libssh.uint32_t len,
                          int is_stderr,
                          void *userdata) with gil:
    # The late native callback path cannot be triggered reliably from Python tests.
    if len == 0 or userdata == NULL or userdata == <void *>None:  # pragma: no cover
        return len  # pragma: no cover
    data_b = <bytes>(<char *>data)[:len]
    raw_subprocess_data = <object>userdata
    if is_stderr:
        raw_subprocess_data.stderr.append(data_b)
    else:
        raw_subprocess_data.stdout.append(data_b)
    return len

cdef class ChannelCallback:
    def __cinit__(self):
        memset(&self.callback, 0, sizeof(self.callback))
        callbacks.ssh_callbacks_init(&self.callback)
        self.callback.channel_data_function = <callbacks.ssh_channel_data_callback>&_process_outputs

    def set_user_data(self, userdata):
        self._userdata = userdata
        if userdata is None:
            self.callback.userdata = NULL
        else:
            self.callback.userdata = <void *>self._userdata

cdef class Channel:
    def __cinit__(self, session):
        self._session = session
        self._libssh_session = get_libssh_session(session)
        self._libssh_channel = libssh.ssh_channel_new(self._libssh_session)

        if self._libssh_channel is NULL:
            raise MemoryError

        self._open_session_with_retries(self._libssh_channel)

    def __dealloc__(self):
        if self._libssh_channel is not NULL:
            libssh.ssh_channel_close(self._libssh_channel)
            libssh.ssh_channel_free(self._libssh_channel)
            self._libssh_channel = NULL

    def request_shell(self):
        self.request_pty()
        rc = libssh.ssh_channel_request_shell(self._libssh_channel)
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to request_shell: [%d]" % rc)

    def request_exec(self, command):
        """Run a shell command without an interactive shell."""
        rc = libssh.ssh_channel_request_exec(self._libssh_channel, command.encode("utf-8"))
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to request_exec: [%d]" % rc)

    def request_pty(self):
        rc = libssh.ssh_channel_request_pty(self._libssh_channel)
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to request pty: [%d]" % rc)

    def request_pty_size(self, terminal, col, row):
        rc = libssh.ssh_channel_request_pty_size(self._libssh_channel, terminal, col, row)
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to request pty with [%d] for terminal [%s], "
                                         "columns [%d] and rows [%d]" % (rc, terminal, col, row))
        rc = libssh.ssh_channel_request_shell(self._libssh_channel)
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to request_shell: [%d]" % rc)

    def poll(self, timeout=-1, stderr=0):
        if timeout < 0:
            rc = libssh.ssh_channel_poll(self._libssh_channel, stderr)
        else:
            rc = libssh.ssh_channel_poll_timeout(self._libssh_channel, timeout, stderr)
        if rc == libssh.SSH_ERROR:
            raise LibsshChannelException("Failed to poll channel: [{0}]".format(rc))
        return rc

    def read_nonblocking(self, size=1024, stderr=0):
        cdef char buffer[1024]
        size_m = size
        if size_m > sizeof(buffer):
            size_m = sizeof(buffer)
        nbytes = libssh.ssh_channel_read_nonblocking(self._libssh_channel, buffer, size_m, stderr)
        if nbytes == libssh.SSH_ERROR:
            # This is what Session._get_session_error_str() does, but we don't have the Python object
            error = libssh.ssh_get_error(<void*>self._libssh_session).decode()
            raise LibsshChannelReadFailure(error)
        elif nbytes == libssh.SSH_EOF:
            return None

        return <bytes>buffer[:nbytes]

    def recv(self, size=1024, stderr=0):
        return self.read_nonblocking(size=size, stderr=stderr)

    def write(self, data: bytes) -> int:
        """
        Write data to the SSH channel.

        :param data: The payload to write to the channel

        :return: Number of bytes written
        """
        cdef const char* c_buf = data

        written = libssh.ssh_channel_write(self._libssh_channel, c_buf, len(data))
        if written == libssh.SSH_ERROR:
            raise LibsshChannelException("Failed to write to ssh channel")
        return written

    def sendall(self, data):
        return self.write(data)

    def read_bulk_response(self, stderr=0, timeout=0.001, retry=5):
        """
        Read the data currently available on the channel.

        :param stderr: Read from stderr instead of stdout when non-zero
        :param timeout: Seconds to wait between read attempts with no data
        :param retry: Number of read attempts

        :return: The data received, or ``b''`` if none is available yet

        :raises LibsshChannelEOFError: If the remote side has closed the
            channel and no data is left to return
        """
        if retry <= 0:
            raise ValueError(
                'Got arg `retry={arg!r}` but it must be greater than 0'.
                format(arg=retry),
            )

        response = b""
        with BytesIO() as recv_buff:
            for _ in range(retry, 0, -1):
                data = self.read_nonblocking(size=1024, stderr=stderr)
                if data is None:
                    if recv_buff.tell():
                        # Return what was read before EOF
                        break
                    raise LibsshChannelEOFError(
                        'The channel has been closed by the remote side',
                    )
                if not data:
                    if timeout:
                        time.sleep(timeout)
                    continue

                recv_buff.write(data)
            response = recv_buff.getvalue()
        return response

    cdef _open_session_with_retries(self, libssh.ssh_channel channel):
        retry = get_session_retries(self._session)

        for attempt in range(retry + 1):
            rc = libssh.ssh_channel_open_session(channel)
            if rc == libssh.SSH_OK:
                break
            if rc == libssh.SSH_AGAIN and attempt < retry:
                continue
            # either SSH_ERROR, or SSH_AGAIN with final attempt
            if rc != libssh.SSH_OK:
                if channel == self._libssh_channel:
                    self._libssh_channel = NULL
                    libssh.ssh_channel_free(channel)
                raise LibsshChannelException(f"Failed to open_session: [{rc}]")

    def exec_command(self, command: str) -> CompletedProcess[bytes]:
        """Execute a UTF-8 command and return captured output as bytes."""
        cdef bytes command_bytes
        cdef int subprocess_return_code
        cdef libssh.ssh_channel channel
        cdef ChannelCallback cb

        command_bytes = command.encode("utf-8")
        raw_subprocess_data = _RawSubprocessData(stdout=[], stderr=[])
        cb = ChannelCallback()

        # request_exec requires a fresh channel each run, so do not use the existing channel
        channel = libssh.ssh_channel_new(self._libssh_session)
        # Native allocator failures cannot be induced deterministically without a test shim.
        if channel is NULL:  # pragma: no cover
            raise MemoryError  # pragma: no cover

        try:
            self._open_session_with_retries(channel)
            cb.set_user_data(raw_subprocess_data)
            callbacks.ssh_set_channel_callbacks(channel, &cb.callback)
            # keep the callback around in the session object to avoid use after free
            self._session.push_callback(cb)

            subprocess_return_code = libssh.ssh_channel_request_exec(channel, command_bytes)
            if subprocess_return_code != libssh.SSH_OK:
                raise LibsshChannelException(
                    "Failed to execute command [{0}]: [{1}]".format(
                        command,
                        subprocess_return_code,
                    ),
                )

            # wait before remote writes all data before closing the channel
            while not libssh.ssh_channel_is_eof(channel):
                subprocess_return_code = libssh.ssh_channel_poll_timeout(
                    channel, _EXEC_EOF_POLL_TIMEOUT_MSEC, 0,
                )
                if subprocess_return_code == libssh.SSH_ERROR:
                    error = self._session._get_session_error_str()
                    raise LibsshChannelException(
                        f"Failed to poll channel: {error}",
                    )

            stdout = b''.join(raw_subprocess_data.stdout)
            stderr = b''.join(raw_subprocess_data.stderr)
            libssh.ssh_channel_send_eof(channel)
            returncode = libssh.ssh_channel_get_exit_status(channel)
            return CompletedProcess(
                args=command,
                returncode=returncode,
                stdout=stdout,
                stderr=stderr,
            )
        finally:
            # Cython coverage does not map this cleanup call in the finally block.
            cb.set_user_data(None)  # pragma: no cover
            if channel is not NULL:
                libssh.ssh_channel_close(channel)
                libssh.ssh_channel_free(channel)
                channel = NULL

    def send_eof(self):
        """Send EOF to the channel, this will close stdin."""
        rc = libssh.ssh_channel_send_eof(self._libssh_channel)
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to ssh_channel_send_eof: [%d]" % rc)

    def send_signal(self, sig):
        """
        Send signal to the remote process.

        :param sig: a signal constant from ``signal``, e.g. ``signal.SIGUSR1``.
        :type sig: signal.Signals
        """
        if not isinstance(sig, signal.Signals):
            raise TypeError(f"Expecting signal.Signals not {type(sig)}")

        sshsig = sig.name.removeprefix("SIG")
        rc = libssh.ssh_channel_request_send_signal(self._libssh_channel, sshsig.encode("utf-8"))
        if rc != libssh.SSH_OK:
            raise LibsshChannelException("Failed to ssh_channel_request_send_signal: [%d]" % rc)

    def get_channel_exit_status(self):
        return libssh.ssh_channel_get_exit_status(self._libssh_channel)

    @property
    def is_eof(self):
        """True if remote has sent an EOF."""
        rc = libssh.ssh_channel_is_eof(self._libssh_channel)
        return rc != 0

    def close(self):
        if self._libssh_channel is not NULL:
            libssh.ssh_channel_close(self._libssh_channel)
            libssh.ssh_channel_free(self._libssh_channel)
            self._libssh_channel = NULL
