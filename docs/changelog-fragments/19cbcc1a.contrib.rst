The macOS jobs that run :command:`brew install libssh` no longer attempt
to update already-installed dependencies -- by :user:`webknjaz`.

This is meant to prevent the respective CI environment from spending
more resources in slow jobs, causing flakiness.
