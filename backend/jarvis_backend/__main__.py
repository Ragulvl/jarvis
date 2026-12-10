import ipaddress
import os
import socket
import sys

import uvicorn

from jarvis_common import logs
from .main import create_app

PORT_FIRST = 8765
PORT_LAST = 8775


def bind_port(host: str, start: int, last: int | None = None) -> socket.socket:
    """Bind and listen on the first free port from start (inclusive) up to last.

    The supervisor already scanned the range before launching us, but another process can still
    grab the port in between (or a stale backend may hold it). Owning a listening socket removes
    the race: uvicorn is handed the socket, so the port it serves is the port we resolved.
    Raises OSError when the whole range is exhausted."""
    if last is None:
        # Default window: scan to 8775. A port outside the window (Docker) was chosen by the
        # caller, so it gets no fallback.
        last = PORT_LAST if PORT_FIRST <= start <= PORT_LAST else start
    last_error: OSError | None = None
    for port in range(start, last + 1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((host, port))
            sock.listen(128)
            return sock
        except OSError as e:
            last_error = e
            sock.close()
    if last_error is not None:
        raise last_error
    raise OSError(f"no free port between {start} and {last}")


def resolve_bind_host(env: dict[str, str] | None = None) -> str:
    """The backend may only bind a loopback address. A non-loopback JARVIS_HOST (Docker needs it to
    reach past the container) is honoured only when JARVIS_ALLOW_REMOTE=1 is set deliberately."""
    env = env if env is not None else dict(os.environ)
    host = (env.get("JARVIS_HOST") or "127.0.0.1").strip()
    if host == "localhost":
        host = "127.0.0.1"
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = False  # a hostname can't be proven loopback
    if loopback:
        return host
    if env.get("JARVIS_ALLOW_REMOTE") == "1":
        return host
    if host != "127.0.0.1":
        return ""  # refused: caller must log and exit
    return host


def main() -> int:
    log = logs.setup("backend")
    host = resolve_bind_host()
    if not host:
        log.error("JARVIS_HOST %r is not a loopback address. Bind 127.0.0.1, or set JARVIS_ALLOW_REMOTE=1 "
                  "deliberately (containers only).", os.environ.get("JARVIS_HOST"))
        return 2
    try:
        port = int(os.environ.get("JARVIS_PORT", str(PORT_FIRST)))
    except ValueError:
        log.error("JARVIS_PORT is not a number: %r", os.environ.get("JARVIS_PORT"))
        return 2
    try:
        sock = bind_port(host, port)
    except OSError:
        log.error("no free port between %s and %s (start %s); another process holds the whole window", port, PORT_LAST, port)
        return 2
    port = sock.getsockname()[1]  # the ACTUAL bound port; runtime.json must publish this one
    # Docker sets both: the window isn't there to share a token with, and the port must reach outside the container.
    app = create_app(port, os.environ.get("JARVIS_TOKEN") or None)
    config = uvicorn.Config(app, host=host, port=port, log_config=None, ws_ping_interval=None)
    server = uvicorn.Server(config)
    app.state.server = server
    try:
        server.run(sockets=[sock])
    except Exception:  # noqa: BLE001
        log.exception("backend crashed")
        return 1
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
