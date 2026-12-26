# Copyright The OpenTelemetry Authors
# SPDX-License-Identifier: Apache-2.0

"""A server giving scripted replies, to test with real sockets and parsers."""

import socket
import threading


def serve(test_case, *replies, path=None):
    """Answer each request with the next reply, then drop the connection.

    Only a single connection is accepted. Returns the arguments a client needs to
    connect, which is over a Unix domain socket if a path is given.
    """
    if path is None:
        listener = socket.create_server(("127.0.0.1", 0))
        address = {"host": "127.0.0.1", "port": listener.getsockname()[1]}
    else:
        listener = socket.create_server(path, family=socket.AF_UNIX)
        address = {"unix_socket_path": path}
    listener.settimeout(10)

    def run():
        with listener:
            connection, _ = listener.accept()
        with connection:
            connection.settimeout(10)
            for reply in replies:
                if not connection.recv(65536):
                    return
                connection.sendall(reply)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    test_case.addCleanup(thread.join, 10)
    # The library name and version are otherwise sent when connecting.
    return address | {"lib_name": None, "lib_version": None}
