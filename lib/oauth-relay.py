#!/usr/bin/env python3
"""Relay MCP OAuth callbacks from the host browser into claude-docker containers.

When Claude Code authenticates an HTTP MCP server it waits for the browser to
hit http://localhost:<port>/callback. Inside a container that listener is on the
container's loopback, so the host browser's redirect lands nowhere.

For every MCP server with a pinned `oauth.callbackPort` in ~/.claude.json,
this relay listens on 127.0.0.1:<port> on the host only while some container
has a listener on that port, i.e. while a sign-in is waiting for its callback.
Each /callback request is replayed inside the running containers with
`docker exec ... curl`; the first container with a listener gets it. No
container ports are published.

Holding the port only on demand leaves it free the rest of the time, so a
Claude running on the host can sign in to the same MCP server too.

Started by the claude-docker launchers. One relay runs at a time (guarded by a
lock file); it detaches and exits once no claude-docker containers are left.
"""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Every claude-docker container is the compose service "claude" in project "docker"
# (named for the compose files' folder). Matching on the image tag instead would miss
# containers started before the image was last rebuilt.
CONTAINER_FILTERS = [
    "--filter", "label=com.docker.compose.project=docker",
    "--filter", "label=com.docker.compose.service=claude",
]
CALLBACK_PATH = "/callback"
LOG_PATH = os.path.join(tempfile.gettempdir(), "claude-docker-oauth-relay.log")
LOCK_PATH = os.path.join(tempfile.gettempdir(), "claude-docker-oauth-relay.lock")
CURL_CONNECTION_REFUSED = 7
POLL_SECONDS = 2
# The launcher starts us just before its container, so don't exit for lack of
# containers until this long after starting.
STARTUP_GRACE_SECONDS = 60
TCP_LISTEN_STATE = "0A"


def pinned_callback_ports():
    """Every oauth.callbackPort in ~/.claude.json (user and local scope)."""
    try:
        with open(os.path.expanduser("~/.claude.json")) as config_file:
            config = json.load(config_file)
    except (OSError, ValueError):
        return []

    server_groups = [config.get("mcpServers") or {}]
    for project in (config.get("projects") or {}).values():
        server_groups.append(project.get("mcpServers") or {})

    ports = set()
    for servers in server_groups:
        for server in servers.values():
            callback_port = (server.get("oauth") or {}).get("callbackPort")
            if isinstance(callback_port, int):
                ports.add(callback_port)
    return sorted(ports)


def running_containers():
    result = subprocess.run(
        ["docker", "ps", "-q"] + CONTAINER_FILTERS,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.split()


def container_listening_ports(container_id):
    """TCP ports with a listener inside the container, from /proc/net/tcp{,6}."""
    result = subprocess.run(
        ["docker", "exec", container_id, "cat", "/proc/net/tcp", "/proc/net/tcp6"],
        capture_output=True,
        text=True,
    )
    # tcp6 may be missing (non-zero exit) while tcp still printed fine.
    ports = set()
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4 or fields[3] != TCP_LISTEN_STATE:
            continue
        _, _, port_hex = fields[1].rpartition(":")
        try:
            ports.add(int(port_hex, 16))
        except ValueError:
            pass
    return ports


def ports_awaiting_callback(callback_ports, container_ids):
    """The pinned callback ports some container is currently listening on."""
    awaiting = set()
    for container_id in container_ids:
        awaiting |= container_listening_ports(container_id) & callback_ports
        if awaiting == callback_ports:
            break
    return awaiting


def deliver_callback(port, path_and_query):
    """Replay the callback inside each container until one has a listener.

    Returns (status, content_type, body, redirect_url), or None if no container
    was waiting.
    """
    container_url = "http://localhost:%d%s" % (port, path_and_query)
    for container_id in running_containers() or []:
        result = subprocess.run(
            [
                "docker", "exec", container_id,
                "curl", "-s", "--max-time", "30", "-o", "-",
                "-w", "\n%{http_code}\t%{content_type}\t%{redirect_url}",
                container_url,
            ],
            capture_output=True,
        )
        if result.returncode == CURL_CONNECTION_REFUSED:
            continue
        if result.returncode != 0:
            log("container %s: curl exited %d" % (container_id, result.returncode))
            continue
        body, _, status_line = result.stdout.rpartition(b"\n")
        status_code, content_type, redirect_url = status_line.decode().split("\t")
        log("delivered callback on port %d to container %s" % (port, container_id))
        return int(status_code), content_type or "text/html", body, redirect_url
    return None


class CallbackRelayHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        port = self.server.server_address[1]
        path = self.path.split("?", 1)[0]

        if path == CALLBACK_PATH:
            delivered = deliver_callback(port, self.path)
            if delivered is None:
                self.respond(
                    502,
                    "text/plain",
                    b"No claude-docker container is waiting for this callback.\n"
                    b"Start the sign-in from /mcp in Claude, then try again.",
                )
            else:
                self.respond(*delivered)
        else:
            self.respond(404, "text/plain", b"Not found")

    def respond(self, status, content_type, body, redirect_url=""):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if redirect_url:
            self.send_header("Location", redirect_url)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        log("%s %s" % (self.address_string(), format % args))


def log(message):
    sys.stderr.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message))
    sys.stderr.flush()


def acquire_single_instance_lock():
    """Hold an exclusive lock for our lifetime; None if another relay has it."""
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock_file.close()
        return None
    return lock_file


def bind(port):
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), CallbackRelayHandler)
    except OSError:
        return None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def release(server):
    server.shutdown()
    server.server_close()


def detach():
    """Fork into the background and send output to the log file."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    log_file = open(LOG_PATH, "a")
    devnull = open(os.devnull)
    os.dup2(devnull.fileno(), sys.stdin.fileno())
    os.dup2(log_file.fileno(), sys.stdout.fileno())
    os.dup2(log_file.fileno(), sys.stderr.fileno())


def main():
    if not pinned_callback_ports():
        return
    lock_file = acquire_single_instance_lock()
    if lock_file is None:
        return  # another relay is already serving

    detach()
    started_at = time.time()
    log("started; watching for containers awaiting an OAuth callback")
    servers_by_port = {}
    ports_reported_busy = set()

    while True:
        container_ids = running_containers()
        if container_ids == [] and time.time() - started_at > STARTUP_GRACE_SECONDS:
            for server in servers_by_port.values():
                release(server)
            log("no claude-docker containers running; exiting")
            return

        callback_ports = set(pinned_callback_ports())
        awaiting = ports_awaiting_callback(callback_ports, container_ids or [])

        for port in sorted(set(servers_by_port) - awaiting):
            release(servers_by_port.pop(port))
            log("released port %d" % port)

        for port in sorted(awaiting - set(servers_by_port)):
            server = bind(port)
            if server is None:
                if port not in ports_reported_busy:
                    log("port %d is awaited in a container but in use on the host; "
                        "will retry" % port)
                    ports_reported_busy.add(port)
                continue
            servers_by_port[port] = server
            ports_reported_busy.discard(port)
            log("holding port %d for a container sign-in" % port)

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
