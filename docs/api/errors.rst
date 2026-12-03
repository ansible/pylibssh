Exceptions
==========

.. py:module:: pylibsshext.errors

.. py:exception:: LibsshException

   Base class of the exceptions raised by this library.

   It inherits from :exc:`Exception`.


.. py:exception:: LibsshChannelException

   Raised when a libssh channel operation fails.

.. py:exception:: LibsshChannelEOFError

   Raised when the remote side has closed a channel and all buffered data
   has been returned. Currently, ``Channel.read_bulk_response()`` raises
   it.

   It inherits from ``LibsshChannelReadFailure``, and therefore from
   :exc:`ConnectionError`, as well as from :exc:`EOFError`, so it can be
   handled as any of them.

.. py:exception:: LibsshSessionException

   Raised when an SSH session operation fails. In particular,
   ``Session.connect()`` raises it when the connection or the
   authentication fails, or when the server disconnects during
   authentication.

   It inherits from :exc:`LibsshException`, and therefore from
   :exc:`Exception`.
