"""Machine-local SSH commands. Only the local provider selects the window or root."""
from __future__ import annotations

import errno
import os
import select
import socket
from time import monotonic

from .cross_lan_tls import StdioStream, remaining
from .errors import ProtocolRefusal


def _half_close(window):
    """End the window's input. A window whose peer has already closed has no input left to end.

    Darwin reports that as ENOTCONN on an AF_UNIX stream; Linux returns 0. Any other error raises.
    """
    try:
        window.shutdown(socket.SHUT_WR)
    except OSError as exc:
        if exc.errno != errno.ENOTCONN:
            raise


def _relay(stream, window, deadline):
    if window.family != socket.AF_UNIX or window.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) != socket.SOCK_STREAM:
        raise ProtocolRefusal("cross_endpoint_unproved", "The local pairing window is unproved.")
    window.getpeername()
    window.setblocking(False)
    peer = window.fileno()
    incoming, outgoing = bytearray(), bytearray()
    input_open = window_open = True
    while window_open or outgoing:
        reads, writes = [], []
        if input_open and not incoming:
            reads.append(stream.reader)
        if window_open and not outgoing:
            reads.append(peer)
        if incoming:
            writes.append(peer)
        if outgoing:
            writes.append(stream.writer)
        readable, writable, _ = select.select(reads, writes, [], remaining(deadline))
        if not readable and not writable:
            raise TimeoutError
        for fd, buffer in ((peer, incoming), (stream.writer, outgoing)):
            if fd in writable:
                try:
                    size = os.write(fd, buffer)
                except BlockingIOError:
                    continue
                if size == 0:
                    raise BrokenPipeError
                del buffer[:size]
        for fd, buffer in ((stream.reader, incoming), (peer, outgoing)):
            if fd in readable:
                try:
                    data = os.read(fd, 16384)
                except BlockingIOError:
                    continue
                if data:
                    buffer.extend(data)
                elif fd == peer:
                    window_open = False
                else:
                    input_open = False
                    _half_close(window)


def run_endpoint(mode, provider, reader, writer):
    """Acquire local authority before duplicating or accessing either protocol descriptor."""
    services = provider()
    if mode == "relay":
        with services.open_pair_window() as (window, expires):
            stream = _stdio(reader, writer)
            try:
                _relay(stream, window, min(expires, monotonic() + 600))
            finally:
                stream.close()
    elif mode == "stdio":
        endpoint = services.start_stdio()
        stream = _stdio(reader, writer)
        try:
            session = endpoint.accept(stream, monotonic() + 15)
            if session is not None:
                with session:
                    from .cross_session import serve_ingress

                    return getattr(services, "serve_ingress", serve_ingress)(session)
        finally:
            stream.close()
    else:
        raise ProtocolRefusal("cross_endpoint_unproved", "The endpoint operation is unproved.")


def _stdio(reader, writer):
    incoming = os.dup(reader)
    try:
        outgoing = os.dup(writer)
    except BaseException:
        os.close(incoming)
        raise
    return StdioStream(incoming, outgoing)
