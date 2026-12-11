"""
PhysBox: MCP - Model Context Protocol Server for Volt, Mesh, and Etch.
Connects LLMs to browser-based simulations via WebSocket relay.
"""

import os
import sys
import json
import random
import string
import tempfile
import time
import base64
import urllib.request
import asyncio
import threading
import contextvars
import functools
import inspect
from pathlib import Path
from typing import Annotated, Any
from fastmcp import FastMCP
from pydantic import Field
try:
    from fastmcp import Image
except ImportError:
    from fastmcp.utilities.types import Image
import websockets

from . import cloud
from .origin import refuse_foreign_origin
from .docs import (
    APP_REPO_DIR,
    get_doc,
    get_reference_docs,
    get_reference_section,
    load_mcp_docs,
)

# ── Configuration & Constants ──────────────────────────────────────────────────

MCP_PORT = int(os.environ.get("MCP_PORT", "3141"))
MCP_WS_PORT = int(os.environ.get("MCP_WS_PORT", "3142"))
# The largest message the hub will take in, which is the hub's own websockets
# limit on inbound frames. Only inbound is capped: the hub can *send* a tab more,
# and a browser takes whatever it is sent. So it binds on a tab's reply, and on a
# command a secondary peer forwards to the primary — physics_load_scene_file's
# scene, sent from a peer, is the one that gets near it.
WS_MAX_MESSAGE = 96 * 1024 * 1024

APPS = {
    "circuit": {"port": 5174, "name": "Volt"},
    "physics": {"port": 5175, "name": "Mesh"},
    "etch":    {"port": 5176, "name": "Etch"},
}

C  = APPS["circuit"]["port"]
Ph = APPS["physics"]["port"]
Et = APPS["etch"]["port"]

# ── Helpers ───────────────────────────────────────────────────────────────────

def _now_ms() -> int:
    return int(time.time() * 1000)

def _wire(data: Any) -> str:
    """JSON for the socket. Compact, because a command can carry a whole scene
    and the default separators add a space after every comma and colon — 2 MB
    on a 17 MB scene, enough to matter against WS_MAX_MESSAGE."""
    return json.dumps(data, separators=(",", ":"))

def compact_dict(**kwargs) -> dict:
    """Return a dictionary containing only non-None values."""
    return {k: v for k, v in kwargs.items() if v is not None}

def _deliver_export(result: Any, out_dir: str | None, extra_keys: tuple[str, ...] = ()) -> dict:
    """Turn an export reply into something an agent can actually hold.

    The browser hands back whole files as base64 — an STL or a G-code program is
    megabytes, and megabytes of base64 returned through an MCP tool is the agent's
    entire context spent on characters it cannot read. So the payloads never leave
    this function: with out_dir they are decoded to disk and the caller gets paths,
    without it the caller gets names and byte counts and knows to ask again with a
    directory. Either way `base64` is stripped from what is returned.
    """
    if not isinstance(result, dict):
        return {"summary": result, "warnings": [], "files": []}
    if result.get("ok") is False:
        raise RuntimeError(result.get("error") or "Export failed in the app with no reason given.")

    files = result.get("files") or []
    out: list[dict] = []
    target = Path(out_dir).expanduser() if out_dir else None
    if target is not None:
        target.mkdir(parents=True, exist_ok=True)

    for f in files:
        name = str(f.get("name") or "export.bin")
        try:
            data = base64.b64decode(f.get("base64") or "")
        except Exception:
            data = b""
        # The app only encodes the bytes when it was told they would be kept, so
        # with no out_dir there is nothing to decode and the size it reported is
        # the only true one. Falling back to len(data) there would report 0.
        size = f.get("bytes")
        if not isinstance(size, int):
            size = len(data)
        if target is not None:
            # basename only: the app names these files, and a name with a path in
            # it has no business deciding where a write lands.
            path = target / Path(name).name
            path.write_bytes(data)
            out.append({"name": name, "path": str(path), "bytes": len(data)})
        else:
            out.append({"name": name, "bytes": size})

    delivered = {
        "summary": result.get("summary"),
        "warnings": result.get("warnings") or [],
        "files": out,
    }
    for key in extra_keys:
        if key in result:
            delivered[key] = result[key]
    if target is None and out:
        delivered["note"] = (
            "File contents were not returned (they are far too large for a tool result). "
            "Call again with out_dir set to a directory to write them to disk."
        )
    return delivered

physics_docs = load_mcp_docs("physics")
circuit_docs = load_mcp_docs("circuit")
etch_docs    = load_mcp_docs("etch")
cloud_docs   = load_mcp_docs("cloud")

# ── Multi-Client Relay & WebSocket Hub State ──────────────────────────────────

is_primary = False
peer_clients: set = set()
peer_pending_requests: dict = {}  # req_id -> (peer_ws, req_id)
peer_local_pending: dict = {}      # req_id -> (mcp_loop, fut)
peer_ws = None
peer_ws_loop = None

async def broadcast_app_status(port: int, connected: bool):
    if not peer_clients:
        return
    msg = json.dumps({"event": "APP_STATUS", "port": port, "connected": connected})
    dead = set()
    for p_ws in list(peer_clients):
        try:
            await p_ws.send(msg)
        except Exception:
            dead.add(p_ws)
    for p_ws in dead:
        peer_clients.discard(p_ws)

# ── Connection Pool ───────────────────────────────────────────────────────────

class AppConnection:
    def __init__(self, port: int):
        self.port = port
        self.ws = None
        self.ws_loop = None
        self.pending: dict[str, asyncio.Future] = {}
        self.connected = False
        # One port, many tabs. Before this, every tab of an app registered on the
        # same AppConnection and each one clobbered `ws`, so a command went to
        # whichever tab had spoken last and a reply came back from whichever tab
        # answered first. That is fine until it isn't: a body created in tab A is
        # invisible to the next command if tab B answers it, and a save answered
        # by a stale tab writes stale data over good data. So keep every tab as
        # its own session and deliberately talk to exactly one of them.
        #
        # Insertion-ordered by design: the last key is the most recently connected
        # session, which is the default target. A reconnecting sessionId is popped
        # before it is re-inserted so it moves to the end rather than doubling up.
        self.sessions: dict[str, dict] = {}
        # None means "no one has chosen", which is the normal case and is why a
        # single-tab agent never has to think about sessions at all.
        self.selected_session: str | None = None
        # Which session each in-flight request went to, so that a tab closing can
        # fail exactly its own requests instead of everyone's.
        self.pending_session: dict[str, str] = {}

    def start(self):
        pass

    def active_session_id(self) -> str | None:
        """The session a command with no tab of its own goes to: the pinned one,
        otherwise the most recently connected. None when there is no such tab —
        including when the pinned tab is away, which `target_session` reports."""
        if self.selected_session:
            return self.selected_session if self.selected_session in self.sessions else None
        if not self.sessions:
            return None
        return next(reversed(self.sessions))

    def target_session(self, explicit: str | None = None) -> str:
        """The session a command goes to, or an error saying why there is none.

        A command may name its tab (the `session` argument every app tool takes),
        which lets agents working side by side each drive their own tab without
        fighting over one pin. Otherwise the pinned tab, otherwise the newest.

        A pinned tab that is away is NOT replaced by another. It used to be: the
        pin was dropped when the tab's socket closed, and a dev-server reload
        closes it for a second or two, so the next command went to whichever tab
        had connected last — often a person's own tab, whose scene it replaced.
        A tab keeps its session id across a reload, so the pin picks up again
        when it reconnects, and until then the command fails and says so."""
        if explicit:
            if explicit in self.sessions:
                return explicit
            open_ = ", ".join(self.sessions) or "none"
            raise RuntimeError(
                f"Tab '{explicit}' is not connected on port {self.port} (it may be reloading; retry in a few "
                f"seconds). Open tabs: {open_}. Nothing was sent to any other tab."
            )
        if self.selected_session and self.selected_session not in self.sessions:
            open_ = ", ".join(self.sessions) or "none"
            raise RuntimeError(
                f"The pinned tab '{self.selected_session}' on port {self.port} is not connected (reloading or "
                f"closed). Nothing was sent to any other tab. Retry in a few seconds, or call use_session to pin "
                f"another (open tabs: {open_}), or use_session with an empty session_id to unpin."
            )
        active = self.active_session_id()
        if active is None:
            raise RuntimeError(f"App on port {self.port} is not connected. Open the app in your browser!")
        return active

    def add_session(self, session_id: str, ws, ws_loop, info: dict) -> None:
        now = _now_ms()
        self.sessions.pop(session_id, None)
        self.sessions[session_id] = {
            "ws": ws,
            "ws_loop": ws_loop,
            "label": info.get("label") or "unnamed",
            "href": info.get("href"),
            "startedAt": info.get("startedAt"),
            "connectedAt": now,
            "lastSeen": now,
        }
        self.ws = ws
        self.ws_loop = ws_loop
        self.connected = True

    def drop_session(self, session_id: str) -> None:
        # The pin stays: see target_session.
        self.sessions.pop(session_id, None)
        if not self.sessions:
            self.connected = False
            self.ws = None
            self.ws_loop = None
        else:
            entry = self.sessions[next(reversed(self.sessions))]
            self.ws = entry["ws"]
            self.ws_loop = entry["ws_loop"]

    def touch(self, session_id: str | None) -> None:
        entry = self.sessions.get(session_id) if session_id else None
        if entry:
            entry["lastSeen"] = _now_ms()

    def describe_sessions(self) -> list[dict]:
        active = self.active_session_id()
        return [
            {
                "sessionId": sid,
                "label": entry["label"],
                "href": entry["href"],
                "startedAt": entry["startedAt"],
                "connectedAt": entry["connectedAt"],
                "lastSeen": entry["lastSeen"],
                "selected": sid == active,
                "pinned": sid == self.selected_session,
            }
            for sid, entry in self.sessions.items()
        ]

    async def send(self, cmd: str, payload: dict | None = None, timeout: float = 10.0) -> Any:
        global is_primary, peer_ws, peer_ws_loop
        
        if is_primary:
            session_id = self.target_session(_session_override.get())
            entry = self.sessions[session_id]
            msg_id = "".join(random.choices(string.ascii_letters, k=8))
            loop = asyncio.get_running_loop()
            fut: asyncio.Future = loop.create_future()
            self.pending[msg_id] = fut
            self.pending_session[msg_id] = session_id
            # The envelope wins over the payload. Spread the other way round, a
            # tool argument called "id" (update_component's component id) landed
            # on top of the request id: the app answered under the component's
            # name, nothing matched the pending future, and every call to those
            # tools timed out after ten seconds having already applied its edit.
            data = {**(payload or {}), "cmd": cmd, "id": msg_id}

            # One socket, not a broadcast — see the note on `sessions`.
            asyncio.run_coroutine_threadsafe(entry["ws"].send(_wire(data)), entry["ws_loop"])

            try:
                return await await_reply(fut, msg_id, cmd, timeout)
            except RuntimeError:
                if not fut.done():
                    fut.cancel()
                self.pending.pop(msg_id, None)
                self.pending_session.pop(msg_id, None)
                raise
        else:
            # Only the hub link is checked here. Whether a tab is open is the
            # primary's to say — it answers a forward for a missing tab with a
            # proper error — and a cached flag that missed one broadcast must
            # not be able to block commands to a tab that is really there.
            if peer_ws is None or peer_ws_loop is None:
                raise RuntimeError(
                    f"App on port {self.port} is not connected or Primary MCP Hub is unavailable. Open the app in your browser!"
                )
            msg_id = "".join(random.choices(string.ascii_letters, k=8))
            loop = asyncio.get_running_loop()
            fut: asyncio.Future = loop.create_future()
            peer_local_pending[msg_id] = (loop, fut)
            
            forward_data = {
                "event": "FORWARD_CMD",
                "id": msg_id,
                "port": self.port,
                "cmd": cmd,
                "payload": payload,
                "session": _session_override.get(),
            }
            asyncio.run_coroutine_threadsafe(peer_ws.send(_wire(forward_data)), peer_ws_loop)
            
            try:
                return await await_reply(fut, msg_id, cmd, timeout)
            except RuntimeError:
                if not fut.done():
                    fut.cancel()
                peer_local_pending.pop(msg_id, None)
                raise

# When each request in flight last showed signs of life: sent, or a WORKING
# beat from the app (a tab sends one every 2 s while a command runs). The wait
# is for `timeout` seconds of silence, not `timeout` in all: loading a scene of
# cloth, an export or a long build runs as long as it needs, and a tab that has
# died or hung is still given up on quickly. Apps that send no beats wait as
# they always did.
_alive: dict = {}  # msg_id -> time.monotonic()
# However long beats keep coming, no request is waited on longer than this.
MAX_WAIT = 900.0


def note_alive(msg_id: str) -> None:
    if msg_id in _alive:
        _alive[msg_id] = time.monotonic()


async def await_reply(fut: asyncio.Future, msg_id: str, cmd: str, timeout: float) -> Any:
    start = time.monotonic()
    _alive[msg_id] = start
    try:
        while True:
            now = time.monotonic()
            left = min(timeout - (now - _alive.get(msg_id, start)), MAX_WAIT - (now - start))
            if left <= 0:
                raise command_timeout_error(cmd, timeout)
            try:
                return await asyncio.wait_for(asyncio.shield(fut), timeout=left)
            except asyncio.TimeoutError:
                continue
    finally:
        _alive.pop(msg_id, None)


def command_timeout_error(cmd: str, timeout: float) -> RuntimeError:
    """What a caller is told when an app command gets no reply in time.

    The command has already been handed to the app, and the app does not stop
    working on it because this side stopped waiting: a slow build carries on and
    lands a few seconds later. Reported as a bare "Timeout", an agent took it to
    mean nothing had happened and sent the command again, and the scene was
    built twice. So the message says the command may have run, and how to find
    out before retrying.
    """
    return RuntimeError(
        f'Timeout waiting for "{cmd}" response ({timeout}s). '
        "The command was delivered and MAY STILL HAVE RUN, or may still be running in the app: "
        "a timeout does not cancel it. Do not simply retry. First check the app's state "
        "(e.g. physics_get_scene_summary or physics_get_objects in Mesh, or the app's get_state / "
        "get_summary tool) to see whether it took effect, and retry only if it did not."
    )

_connections: dict[int, AppConnection] = {}

def get_conn(port: int) -> AppConnection:
    if port not in _connections:
        _connections[port] = AppConnection(port)
    return _connections[port]

async def _cmd(cmd: str, payload: dict | None = None, app: str = "physics") -> Any:
    port = APPS[app]["port"]
    return await get_conn(port).send(cmd, payload, timeout=120.0)

def _fmt(res: Any) -> Any:
    return res

# ── Session control ───────────────────────────────────────────────────────────
#
# Session state lives on the primary only: it is the process holding the browser
# sockets, so anywhere else it would be a copy that goes stale. A secondary peer
# therefore asks the primary rather than keeping its own table, and it asks over
# the FORWARD_CMD channel that already exists — these two pseudo-commands are
# recognised by the primary's handler and answered locally instead of being
# passed on to a tab. The double underscores are there so they can never collide
# with a real browser command name.
LIST_SESSIONS_CMD = "__list_sessions__"
USE_SESSION_CMD   = "__use_session__"
SESSION_CONTROL_CMDS = (LIST_SESSIONS_CMD, USE_SESSION_CMD)

def local_list_sessions() -> list[dict]:
    """Every browser session on every known app port, primary-side."""
    out = []
    for app_id, app in APPS.items():
        conn = _connections.get(app["port"])
        sessions = conn.describe_sessions() if conn else []
        out.append({
            "id": app_id,
            "name": app["name"],
            "port": app["port"],
            "sessions": sessions,
        })
    return out

def local_use_session(port: int, session_id: str) -> dict:
    conn = _connections.get(int(port))
    if not session_id:
        if conn:
            conn.selected_session = None
        return {"port": int(port), "sessionId": None, "unpinned": True}
    known = list(conn.sessions.keys()) if conn else []
    if session_id not in known:
        raise RuntimeError(
            f"No session '{session_id}' on port {port}. "
            f"Open sessions there: {', '.join(known) if known else '(none — open the app in your browser)'}"
        )
    conn.selected_session = session_id
    entry = conn.sessions[session_id]
    return {"port": int(port), "sessionId": session_id, "label": entry["label"], "href": entry["href"]}

def handle_session_control(cmd: str, payload: dict | None) -> Any:
    payload = payload or {}
    if cmd == LIST_SESSIONS_CMD:
        return local_list_sessions()
    return local_use_session(payload.get("port"), payload.get("sessionId"))

async def send_session_control(cmd: str, payload: dict | None = None, timeout: float = 10.0) -> Any:
    """Run a session-control command wherever the sessions actually are. On the
    primary that is right here; on a peer it is a FORWARD_CMD like any other,
    which is why this does not go through AppConnection.send — there is no port
    to be connected to, and a peer must be able to list sessions even when the
    app it is asking about has none."""
    if is_primary:
        return handle_session_control(cmd, payload)
    if peer_ws is None or peer_ws_loop is None:
        raise RuntimeError("Primary MCP Hub is unavailable, so browser sessions cannot be listed.")
    msg_id = "".join(random.choices(string.ascii_letters, k=8))
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    peer_local_pending[msg_id] = (loop, fut)
    forward_data = {
        "event": "FORWARD_CMD",
        "id": msg_id,
        "port": (payload or {}).get("port"),
        "cmd": cmd,
        "payload": payload,
    }
    asyncio.run_coroutine_threadsafe(peer_ws.send(json.dumps(forward_data)), peer_ws_loop)
    try:
        return await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        peer_local_pending.pop(msg_id, None)
        raise RuntimeError(f'Timeout waiting for "{cmd}" response ({timeout}s)')

def probe_port(port: int) -> dict:
    try:
        with urllib.request.urlopen(f"http://localhost:{port}", timeout=1.5) as r:
            return {"open": True, "status": r.status}
    except Exception:
        return {"open": False}

# ── WebSocket Bridge (Primary Hub or Secondary Peer Client) ───────────────────

async def ws_handler(ws):
    conn = None
    is_peer = False
    peer_id = None
    session_id = None
    ws_loop = asyncio.get_running_loop()
    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except Exception:
                continue

            event = msg.get("event")

            if event == "HELLO":
                app_key = msg.get("app")
                app_info = APPS.get(app_key)
                if app_info:
                    conn = get_conn(app_info["port"])
                    # A tab that predates the session protocol sends no sessionId.
                    # Give it one derived from its own socket so it is a session
                    # like any other — it just cannot survive a reload, which is
                    # exactly what "old client" means here.
                    session_id = msg.get("sessionId") or f"conn-{id(ws):x}"
                    conn.add_session(session_id, ws, ws_loop, {
                        "label": msg.get("label") or (None if msg.get("sessionId") else "unknown (old client)"),
                        "href": msg.get("href"),
                        "startedAt": msg.get("startedAt"),
                    })
                    print(f"Registered browser session {session_id} for {app_info['name']} on port {app_info['port']} ({len(conn.sessions)} open)", file=sys.stderr)
                    # A signed-in tab can offer its own session as a fallback
                    # credential for the cloud tools, so an agent needs no setup at
                    # all while the app is open. Deliberately the last source
                    # `cloud.resolve_token` tries: this socket is unauthenticated,
                    # so anything reaching it could have offered a token too.
                    cloud.set_browser_token(msg.get("token"))
                    await ws.send(json.dumps({"event": "CONNECTED", "role": "browser"}))
                    await broadcast_app_status(app_info["port"], True)
                else:
                    print(f"Unknown app connected: {app_key}", file=sys.stderr)

            elif event == "HELLO_PEER":
                is_peer = True
                peer_id = msg.get("peer_id")
                peer_clients.add(ws)
                print(f"Registered secondary MCP peer instance ({peer_id})", file=sys.stderr)
                status = {port: conn.connected for port, conn in _connections.items()}
                await ws.send(json.dumps({"event": "PEER_CONNECTED", "peer_id": peer_id, "apps": status}))

            elif event == "FORWARD_CMD":
                req_id = msg.get("id")
                port = msg.get("port")
                cmd = msg.get("cmd")
                payload = msg.get("payload")
                
                if cmd in SESSION_CONTROL_CMDS:
                    # Never reaches a tab: the peer is asking the primary about its
                    # own session table, so answer it here.
                    try:
                        await ws.send(json.dumps({
                            "event": "PEER_RESULT", "id": req_id,
                            "data": handle_session_control(cmd, payload), "error": None,
                        }))
                    except Exception as e:
                        await ws.send(json.dumps({"event": "PEER_RESULT", "id": req_id, "error": str(e)}))
                    continue

                target_conn = get_conn(port) if port else None
                target_session = None
                target_error = f"App on port {port} is not connected. Open the app in your browser!"
                if target_conn:
                    try:
                        target_session = target_conn.target_session(msg.get("session"))
                    except RuntimeError as e:
                        target_error = str(e)
                if target_session is None:
                    await ws.send(json.dumps({
                        "event": "PEER_RESULT",
                        "id": req_id,
                        "error": target_error,
                    }))
                else:
                    entry = target_conn.sessions[target_session]
                    peer_pending_requests[req_id] = (ws, req_id)
                    cmd_data = {**(payload or {}), "cmd": cmd, "id": req_id}  # envelope wins; see AppConnection.send
                    asyncio.run_coroutine_threadsafe(entry["ws"].send(_wire(cmd_data)), entry["ws_loop"])

            elif event == "WORKING":
                # Still at work on it: here, or on a peer that forwarded it.
                msg_id = msg.get("id", "")
                if conn:
                    conn.touch(session_id)
                note_alive(msg_id)
                peer_item = peer_pending_requests.get(msg_id)
                if peer_item and peer_item[0] in peer_clients:
                    await peer_item[0].send(json.dumps({"event": "PEER_WORKING", "id": peer_item[1]}))

            elif event in ("RESULT", "ERROR"):
                msg_id = msg.get("id", "")
                if conn:
                    conn.touch(session_id)
                    conn.pending_session.pop(msg_id, None)
                    fut = conn.pending.pop(msg_id, None)
                    if fut and not fut.done():
                        mcp_loop = fut.get_loop()
                        if event == "ERROR":
                            err_msg = msg.get("error", "unknown")
                            mcp_loop.call_soon_threadsafe(fut.set_exception, RuntimeError(err_msg))
                        else:
                            mcp_loop.call_soon_threadsafe(fut.set_result, msg.get("data"))
                
                peer_item = peer_pending_requests.pop(msg_id, None)
                if peer_item:
                    p_ws, orig_id = peer_item
                    if p_ws in peer_clients:
                        await p_ws.send(json.dumps({
                            "event": "PEER_RESULT",
                            "id": orig_id,
                            "data": msg.get("data"),
                            "error": msg.get("error") if event == "ERROR" else None
                        }))

    except Exception as e:
        print(f"Error in WebSocket handler on port {MCP_WS_PORT}: {e}", file=sys.stderr)
    finally:
        if is_peer and ws in peer_clients:
            peer_clients.remove(ws)
            dead_reqs = [req_id for req_id, (p_ws, _) in peer_pending_requests.items() if p_ws is ws]
            for req_id in dead_reqs:
                peer_pending_requests.pop(req_id, None)
                
        if conn and session_id and conn.sessions.get(session_id, {}).get("ws") is ws:
            conn.drop_session(session_id)
            # Only the requests that went to *this* tab are dead; another tab's
            # in-flight work is none of this socket's business. If that leaves no
            # tabs at all the port really is down, and the peers are told so.
            dead = [mid for mid, sid in conn.pending_session.items() if sid == session_id]
            for mid in dead:
                conn.pending_session.pop(mid, None)
                fut = conn.pending.pop(mid, None)
                if fut and not fut.done():
                    fut.get_loop().call_soon_threadsafe(fut.set_exception, RuntimeError("WebSocket disconnected"))
            if not conn.sessions:
                asyncio.create_task(broadcast_app_status(conn.port, False))
                for fut in list(conn.pending.values()):
                    if not fut.done():
                        mcp_loop = fut.get_loop()
                        mcp_loop.call_soon_threadsafe(fut.set_exception, RuntimeError("WebSocket disconnected"))
                conn.pending.clear()
                conn.pending_session.clear()

async def run_peer_client_loop():
    global peer_ws, peer_ws_loop
    peer_ws_url = f"ws://localhost:{MCP_WS_PORT}"
    try:
        async with websockets.connect(peer_ws_url, max_size=WS_MAX_MESSAGE) as ws:
            peer_ws = ws
            peer_ws_loop = asyncio.get_running_loop()
            peer_id = "".join(random.choices(string.ascii_letters, k=8))
            await ws.send(json.dumps({"event": "HELLO_PEER", "peer_id": peer_id}))
            print(f"Connected to Primary MCP Hub at {peer_ws_url}", file=sys.stderr)
            
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                
                event = msg.get("event")
                if event == "PEER_CONNECTED":
                    apps = msg.get("apps", {})
                    for p_str, conn_state in apps.items():
                        get_conn(int(p_str)).connected = bool(conn_state)
                
                elif event == "APP_STATUS":
                    # Every port, not only ones this peer has already touched. A
                    # tab that connected after this peer joined arrives here for a
                    # port the join snapshot never listed, and dropping it left the
                    # peer refusing every command to a tab the primary could reach.
                    port = msg.get("port")
                    if isinstance(port, int):
                        get_conn(port).connected = bool(msg.get("connected"))
                
                elif event == "PEER_WORKING":
                    note_alive(msg.get("id", ""))

                elif event == "PEER_RESULT":
                    msg_id = msg.get("id")
                    item = peer_local_pending.pop(msg_id, None)
                    if item:
                        mcp_loop, fut = item
                        if not fut.done():
                            if "error" in msg and msg["error"] is not None:
                                mcp_loop.call_soon_threadsafe(fut.set_exception, RuntimeError(msg["error"]))
                            else:
                                mcp_loop.call_soon_threadsafe(fut.set_result, msg.get("data"))
    except Exception as e:
        print(f"Secondary MCP Peer connection closed/failed: {e}", file=sys.stderr)
    finally:
        peer_ws = None
        peer_ws_loop = None
        for msg_id, (mcp_loop, fut) in list(peer_local_pending.items()):
            if not fut.done():
                mcp_loop.call_soon_threadsafe(fut.set_exception, RuntimeError("Primary MCP Hub disconnected"))
        peer_local_pending.clear()

def start_ws_bridge():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def run_bridge_loop():
        global is_primary
        while True:
            try:
                # Loopback, not 0.0.0.0, and only the apps' own origins. This hub has
                # no shared secret and it can drive a machine with a spinning cutter
                # in it, so it has no business being reachable from the LAN, or from
                # any other web page open in the browser (see origin.py).
                #
                # More so now that the machine tools can start motion rather than
                # only trim it. The arming gate in the app is what stands between
                # an agent and a moving axis; this is what stands between anyone
                # on the network and the agent's side of that gate. Both are
                # needed — the gate answers "may this agent move the machine",
                # not "whose agent is this".
                async with websockets.serve(
                    ws_handler, "127.0.0.1", MCP_WS_PORT, max_size=WS_MAX_MESSAGE,
                    process_request=refuse_foreign_origin,
                ):
                    is_primary = True
                    print(f"MCP Primary WebSocket Hub listening on ws://localhost:{MCP_WS_PORT}", file=sys.stderr)
                    await asyncio.Future()
            except OSError:
                is_primary = False
                print(f"Port {MCP_WS_PORT} in use. Running as Secondary MCP Peer connected to Primary Hub.", file=sys.stderr)
                await run_peer_client_loop()
                await asyncio.sleep(1.0)
            except Exception as e:
                print(f"Unexpected error in WS bridge loop: {e}", file=sys.stderr)
                await asyncio.sleep(2.0)

    loop.run_until_complete(run_bridge_loop())

threading.Thread(target=start_ws_bridge, daemon=True).start()


# ── MCP Server Initialization ─────────────────────────────────────────────────

mcp = FastMCP(
    "physbox-mcp",
    instructions=(
        "PhysBox: MCP - Model Context Protocol server for Volt (5174), Mesh (5175) "
        "and Etch (5176). "
        "Call detect_apps first to confirm which apps are running."
    ),
)

# ── A tab per command ─────────────────────────────────────────────────────────
#
# Every tool that talks to an app takes an optional `session`: the id of the tab
# (from list_sessions) that this one command goes to. A pin is one setting for
# everyone talking to the hub, so two agents each pinning their own tab took it
# from each other between calls; naming the tab per command needs no shared
# state at all. Added here, once, rather than to two hundred signatures: the
# wrapper appends the parameter and puts its value where AppConnection.send
# and the peer forward read it.

_session_override: contextvars.ContextVar[str | None] = contextvars.ContextVar("session_override", default=None)

_SESSION_PARAM = inspect.Parameter(
    "session",
    inspect.Parameter.KEYWORD_ONLY,
    default=None,
    annotation=Annotated[str | None, Field(description=(
        "Optional. The id of the browser tab (from list_sessions) to send this command to, instead of the "
        "pinned or most recent tab. Use it when more than one agent or person is working in the same app."
    ))],
)

# Tools that never reach a tab, or that already name one.
_NO_SESSION_PARAM = {"detect_apps", "list_sessions", "use_session"}

_register_tool = mcp.tool

def _tool_with_session(*args, **kwargs):
    register = _register_tool(*args, **kwargs)

    def decorate(fn):
        if fn.__name__ in _NO_SESSION_PARAM or fn.__name__.startswith("physbox_") or not inspect.iscoroutinefunction(fn):
            return register(fn)

        @functools.wraps(fn)
        async def with_session(*a, session: str | None = None, **kw):
            token = _session_override.set(session or None)
            try:
                return await fn(*a, **kw)
            finally:
                _session_override.reset(token)

        sig = inspect.signature(fn)
        with_session.__signature__ = sig.replace(parameters=[*sig.parameters.values(), _SESSION_PARAM])
        # functools.wraps points the signature back at fn; the schema must see the new one.
        del with_session.__wrapped__
        with_session.__annotations__ = {**fn.__annotations__, "session": _SESSION_PARAM.annotation}
        return register(with_session)

    return decorate

mcp.tool = _tool_with_session

# ── Universal Tools ───────────────────────────────────────────────────────────

@mcp.tool()
async def detect_apps() -> list[dict]:
    """
    Check which of the three local apps are currently running.
    Returns port, app name, HTTP status, and WebSocket connection status.
    Call this first to discover which apps are active.
    """
    # Sessions live on the primary, so on a peer this is a round trip. It is a
    # best-effort one: if the primary is unreachable the app list is still worth
    # returning, just without the session columns.
    try:
        by_port = {entry["port"]: entry["sessions"] for entry in await send_session_control(LIST_SESSIONS_CMD)}
    except Exception:
        # Falls back to whatever this process knows, which on a primary that has
        # not finished binding its port yet is the right answer anyway, and on a
        # peer with no hub is an honest empty list.
        by_port = {entry["port"]: entry["sessions"] for entry in local_list_sessions()}

    results = []
    for app_id, app in APPS.items():
        probe = probe_port(app["port"])
        conn = get_conn(app["port"])
        sessions = by_port.get(app["port"], [])
        selected = next((s["sessionId"] for s in sessions if s.get("selected")), None)
        pinned = any(s.get("pinned") for s in sessions)
        row = {
            "id": app_id,
            "name": app["name"],
            "port": app["port"],
            "httpOpen": probe["open"],
            "wsConnected": conn.connected,
            "sessionCount": len(sessions),
            "selectedSession": selected,
        }
        if len(sessions) > 1 and not pinned:
            # Say so rather than let an agent assume its commands are going where
            # it is looking. Two tabs with no choice made is exactly the situation
            # that used to produce silently split state.
            row["note"] = (
                f"{len(sessions)} browser tabs are open on port {app['port']} and none has been chosen; "
                f"commands go to the most recent one ({selected}). "
                "Call list_sessions to see them, then use_session to pin one or pass its id as "
                "`session` on each command."
            )
        results.append(row)
    return results

@mcp.tool()
async def send_command(port: int, cmd: str, payload: dict | None = None) -> Any:
    """
    Send a raw bridge command to an app and return its reply, for what no tool
    covers. port: 5174 Volt, 5175 Mesh, 5176 Etch. cmd is the
    bridge's name (e.g. 'GET_SCENE_SUMMARY'), payload its fields in camelCase.
    Mesh, Etch and Volt answer cmd='LIST_COMMANDS' with every command they take; prefer the
    named tool where there is one, since it documents and checks its arguments.
    """
    return await get_conn(port).send(cmd, payload)

@mcp.tool(description=get_doc(physics_docs, "list_sessions", (
    "List every browser tab (session) currently connected to each app, with its sessionId, "
    "label, page url, when the tab started and when it connected, and which one commands are "
    "currently being sent to. Commands go to exactly one tab per app — the pinned one, or the "
    "most recently connected if none is pinned. Use this when more than one tab is open and you "
    "need to know which one you are driving, then use_session to pin a different one."
)))
async def list_sessions() -> Any:
    return await send_session_control(LIST_SESSIONS_CMD)

@mcp.tool(description=get_doc(physics_docs, "use_session", (
    "Pin one browser tab as the target for every subsequent command on that app's port, so work "
    "stays in one tab instead of following whichever tab connected last. port is the app port "
    "(5174 Volt, 5175 Mesh, 5176 Etch); session_id comes from list_sessions. The pin "
    "holds while that tab reloads: commands fail until it is back rather than going to another tab. "
    "An empty session_id unpins. To drive one tab without a pin, pass session on each command."
)))
async def use_session(port: int, session_id: str) -> Any:
    return await send_session_control(USE_SESSION_CMD, {"port": port, "sessionId": session_id})

@mcp.tool(description=get_doc(physics_docs, "physics_export_cast", (
    "Export the current Mesh scene as a casting pattern: pattern/mould geometry plus gating, sized "
    "for the chosen metal's shrinkage. Returns a summary, any warnings, and the list of files "
    "produced — NOT their contents. Pass out_dir to actually get the files: each is written there "
    "and the returned path tells you where. Without out_dir you only learn the names and sizes. "
    "method is 'sand' (a reusable pattern rammed in sand, which must draw) or 'lost-pla' (a "
    "pattern invested in plaster and burnt out, which may have undercuts). parting_from_base_mm "
    "places the parting line and riser options apply to sand only (default: chosen automatically). "
    "sprue_dia_mm and riser_dia_mm of 0 mean size them from the part."
)))
async def physics_export_cast(
    metal: str = "aluminium",
    method: str = "sand",
    parting_from_base_mm: float | str | None = None,
    add_gating: bool = True,
    sprue_dia_mm: float = 0,
    sprue_at_mm: list[float] | None = None,
    riser_dia_mm: float = 0,
    riser_at_mm: list[float] | None = None,
    add_riser: bool = True,
    riser_type: str | None = None,
    pouring_cup: bool | None = None,
    split_pattern: bool | None = None,
    sand_pins: str | None = None,
    cope_drag_height_mm: float | None = None,
    master_id: str | None = None,
    draft_deg: float | None = None,
    draft_mode: str | None = None,
    pull_direction: str | None = None,
    include_vents: bool | None = None,
    vent_dia_mm: float | None = None,
    max_vents: int | None = None,
    shrink_percent: float | None = None,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        metal=metal,
        method=method,
        masterId=master_id,
        draftDeg=draft_deg,
        draftMode=draft_mode,
        shrinkPercent=shrink_percent,
        partingFromBaseMm=parting_from_base_mm,
        addGating=add_gating,
        sprueDiaMm=sprue_dia_mm,
        sprueAtMm=sprue_at_mm,
        riserDiaMm=riser_dia_mm,
        riserAtMm=riser_at_mm,
        addRiser=add_riser,
        riserType=riser_type,
        pouringCup=pouring_cup,
        splitPattern=split_pattern,
        sandPins=sand_pins,
        pullDirection=pull_direction,
        includeVents=include_vents,
        ventDiaMm=vent_dia_mm,
        maxVents=max_vents,
        copeDragHeightMm=cope_drag_height_mm,
        # With nowhere to put the file there is no reason to encode a megabyte
        # of mesh, push it through a socket and throw it away at this end.
        includeFiles=out_dir is not None,
    )
    # 180s because this is real geometry work in a worker, not a state read: a
    # slicing pass over a dense mesh will blow straight through the usual 60.
    result = await get_conn(Ph).send("EXPORT_CAST", payload, timeout=180.0)
    return _deliver_export(result, out_dir, extra_keys=("molded",))

@mcp.tool(description=get_doc(physics_docs, "physics_export_print", (
    "Export the Mesh scene, or the bodies in ids, as an STL or 3MF print file at true size in mm. "
    "Returns each part's size and the files produced — NOT their contents. Pass out_dir to get the "
    "files: each is written there and the returned path tells you where."
)))
async def physics_export_print(
    ids: list[str] | None = None,
    format: str = "stl",
    separate: bool | None = None,
    plate: bool | None = None,
    filaments: int | None = None,
    palette: list[str] | None = None,
    bed_mm: list[float] | None = None,
    margin_mm: float | None = None,
    filename: str | None = None,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        ids=ids,
        format=format,
        separate=separate,
        plate=plate,
        filaments=filaments,
        palette=palette,
        bedMm=bed_mm,
        marginMm=margin_mm,
        filename=filename,
        includeFiles=out_dir is not None,
    )
    # Built from the scene graph rather than the canvas, but a scene of
    # patterned or boolean parts is still real geometry work.
    result = await get_conn(Ph).send("EXPORT_PRINT", payload, timeout=120.0)
    return _deliver_export(result, out_dir)

@mcp.tool(description=get_doc(physics_docs, "physics_make_pour_box", (
    "Make a printed pour box (base with a groove, sleeve, optional hole through the silicone for a wick, a pour or a fixing) for casting a silicone "
    "mold of a master in the Mesh scene. Reports the fill line and the silicone in grams; apply=True "
    "adds the pieces to the scene; out_dir writes their STLs."
)))
async def physics_make_pour_box(
    body_id: str | None = None,
    cover_mm: float | None = None,
    silicone_budget_g: float | None = None,
    wall_mm: float | None = None,
    clearance_mm: float | None = None,
    base_mm: float | None = None,
    groove_mm: float | None = None,
    freeboard_mm: float | None = None,
    rim_mm: float | None = None,
    pull_direction: str | None = None,
    shape: str | None = None,
    pin: bool | None = None,
    pin_dia_mm: float | None = None,
    silicone: str | None = None,
    hole: str | None = None,
    hole_dia_mm: float | None = None,
    hole_at_mm: list[float] | None = None,
    split_sleeve: bool | None = None,
    apply: bool = False,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        bodyId=body_id,
        coverMm=cover_mm,
        siliconeBudgetG=silicone_budget_g,
        wallMm=wall_mm,
        clearanceMm=clearance_mm,
        baseMm=base_mm,
        grooveMm=groove_mm,
        freeboardMm=freeboard_mm,
        rimMm=rim_mm,
        pullDirection=pull_direction,
        shape=shape,
        pin=pin,
        pinDiaMm=pin_dia_mm,
        silicone=silicone,
        hole=hole,
        holeDiaMm=hole_dia_mm,
        holeAtMm=hole_at_mm,
        splitSleeve=split_sleeve,
        apply=apply or None,
        includeFiles=out_dir is not None,
    )
    result = await get_conn(Ph).send("MAKE_POUR_BOX", payload, timeout=120.0)
    return _deliver_export(result, out_dir)

@mcp.tool(description=get_doc(physics_docs, "physics_make_slip_mold", (
    "Make a plaster mold for slip casting the part in the Mesh scene, in n pieces (sides round the pour "
    "axis plus an optional tapered base), and a printed case per piece that casts it in plaster. Reports "
    "the pieces, plaster and slip; simulate_cast=True also casts it (clay wall built, drained, fired); "
    "apply=True adds them to the scene; out_dir writes the cases' STLs."
)))
async def physics_make_slip_mold(
    body_id: str | None = None,
    sides: int | str | None = None,
    base: bool | str | None = None,
    slip: str | None = None,
    shrink_percent: float | None = None,
    plaster_mm: float | None = None,
    plaster_budget_g: float | None = None,
    spare_height_mm: float | None = None,
    spare_dia_mm: float | None = None,
    spare_at_mm: list[float] | None = None,
    fill_inside: bool | None = None,
    natch_dia_mm: float | None = None,
    split_deg: float | None = None,
    pull_direction: str | None = None,
    base_taper_deg: float | None = None,
    draft_deg: float | None = None,
    case_wall_mm: float | None = None,
    freeboard_mm: float | None = None,
    split_case: bool | None = None,
    simulate_cast: bool | None = None,
    cast_wall_mm: float | None = None,
    apply: bool = False,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        bodyId=body_id,
        sides=sides,
        base=base,
        slip=slip,
        shrinkPercent=shrink_percent,
        plasterMm=plaster_mm,
        plasterBudgetG=plaster_budget_g,
        spareHeightMm=spare_height_mm,
        spareDiaMm=spare_dia_mm,
        spareAtMm=spare_at_mm,
        fillInside=fill_inside,
        natchDiaMm=natch_dia_mm,
        splitDeg=split_deg,
        pullDirection=pull_direction,
        baseTaperDeg=base_taper_deg,
        draftDeg=draft_deg,
        caseWallMm=case_wall_mm,
        freeboardMm=freeboard_mm,
        splitCase=split_case,
        simulateCast=simulate_cast,
        castWallMm=cast_wall_mm,
        apply=apply or None,
        includeFiles=out_dir is not None,
    )
    result = await get_conn(Ph).send("MAKE_SLIP_MOLD", payload, timeout=180.0)
    return _deliver_export(result, out_dir)

@mcp.tool(description=get_doc(physics_docs, "physics_add_draft", (
    "Taper the given Mesh bodies (default every body) to pull straight up along the scene's Z as they "
    "stand, from their lowest point, baked into the part as one undo step. keep='top' (default) adds "
    "material toward the base; keep='base' removes it toward the top."
)))
async def physics_add_draft(
    body_id: str | None = None,
    draft_deg: float = 2,
    keep: str | None = None,
    parting_from_base_mm: float | None = None,
    pull_direction: str | None = None,
) -> Any:
    payload = compact_dict(
        bodyId=body_id,
        draftDeg=draft_deg,
        keep=keep,
        partingFromBaseMm=parting_from_base_mm,
        pullDirection=pull_direction,
    )
    return await get_conn(Ph).send("ADD_DRAFT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_cast_prep", (
    "Prepare every part in the Mesh scene for casting, in the model itself: chamfer outside edges, "
    "fillet inside corners and, for method 'sand', bake draft into every part. Calling it again "
    "re-applies from the originals. off=True restores the original shapes; bake=True keeps the "
    "prepared ones. While draft is on, edits to bodies are refused."
)))
async def physics_set_cast_prep(
    method: str = "sand",
    master_id: str | None = None,
    draft_deg: float | None = None,
    draft_mode: str = "add",
    edges: bool = True,
    edge_size_mm: float | None = None,
    parting_from_base_mm: float | str | None = None,
    off: bool = False,
    bake: bool = False,
) -> Any:
    payload = compact_dict(
        method=method,
        masterId=master_id,
        draftDeg=draft_deg,
        draftMode=draft_mode,
        edges=edges,
        edgeSizeMm=edge_size_mm,
        partingFromBaseMm=parting_from_base_mm,
        off=off or None,
        bake=bake or None,
    )
    # Finding every part's edges and compiling its roundings goes through the
    # OpenSCAD workers one body at a time, so a busy scene takes a while.
    return await get_conn(Ph).send("SET_CAST_PREP", payload, timeout=180.0)

@mcp.tool(description=get_doc(physics_docs, "physics_split_for_print", (
    "Cut a Mesh body into sections that fit the 3D printer's bed, each turned to need the least "
    "support, with dowel holes, printed pegs or plain faces on the cuts. Reports the sections and "
    "exact checks; test_assembly=True also reassembles them in MuJoCo and reports how each joint "
    "seats; apply=True replaces the body with its sections (one undo step)."
)))
async def physics_split_for_print(
    body_id: str | None = None,
    with_ids: list[str] | None = None,
    bed_mm: list[float] | None = None,
    joinery: str = "dowel",
    diameter_mm: float | None = None,
    length_mm: float | None = None,
    clearance_mm: float | None = None,
    min_wall_mm: float | None = None,
    margin_mm: float | None = None,
    max_sections: int | None = None,
    test_assembly: bool = False,
    apply: bool = False,
    placement: str | None = None,
    center_origin: bool = False,
    name: str | None = None,
) -> Any:
    payload = compact_dict(
        bodyId=body_id,
        withIds=with_ids,
        bedMm=bed_mm,
        joinery=joinery,
        diameterMm=diameter_mm,
        lengthMm=length_mm,
        clearanceMm=clearance_mm,
        minWallMm=min_wall_mm,
        marginMm=margin_mm,
        maxSections=max_sections,
        testAssembly=test_assembly or None,
        apply=apply or None,
        placement=placement,
        centerOrigin=center_origin or None,
        name=name,
    )
    # The search builds hundreds of solids for a big part, and an assembly test
    # is a MuJoCo run per joint; both are worker jobs measured in seconds.
    return await get_conn(Ph).send("SPLIT_FOR_PRINT", payload, timeout=300.0)

@mcp.tool(description=get_doc(physics_docs, "physics_timber_breakdown", (
    "Break a Mesh body (a box or cabinet, or framed furniture such as a table) into wooden parts "
    "cut on a saw: cut list, joinery, hardware, glue-up guide and optional CNC setups. "
    "mode 'auto' | 'planks' | 'frame'. apply=True splits it into one scene body per part."
)))
async def physics_timber_breakdown(
    body_id: str | None = None,
    with_ids: list[str] | None = None,
    mode: str = "auto",
    joint_type: str | None = None,
    hollow_interior: bool | None = None,
    board_thickness_mm: float | None = None,
    wall_thickness_mm: float | None = None,
    max_board_width_mm: float | None = None,
    max_board_length_mm: float | None = None,
    finger_width_mm: float | None = None,
    dowel_dia_mm: float | None = None,
    dowel_length_mm: float | None = None,
    joint_mode: str | None = None,
    cutter_dia_mm: float | None = None,
    tenon_length_mm: float | None = None,
    shoulder_mm: float | None = None,
    tenon_corner_fit: str | None = None,
    tenon_cut_method: str | None = None,
    edge_profile: str | None = None,
    edge_radius_mm: float | None = None,
    stop_margin_mm: float | None = None,
    tabletop_clips: bool | None = None,
    cnc_bed_mm: list[float] | None = None,
    stock_length_mm: float | None = None,
    clearance_mm: float | None = None,
    apply: bool = False,
    placement: str = "replace",
    include_gcode: bool = False,
) -> Any:
    payload = compact_dict(
        bodyId=body_id,
        withIds=with_ids,
        # 'auto' is the bridge's behaviour when no mode is given.
        mode=None if mode == "auto" else mode,
        jointType=joint_type,
        hollowInterior=hollow_interior,
        boardThicknessMm=board_thickness_mm,
        wallThicknessMm=wall_thickness_mm,
        maxBoardWidthMm=max_board_width_mm,
        maxBoardLengthMm=max_board_length_mm,
        fingerWidthMm=finger_width_mm,
        dowelDiaMm=dowel_dia_mm,
        dowelLengthMm=dowel_length_mm,
        jointMode=joint_mode,
        cutterDiaMm=cutter_dia_mm,
        tenonLengthMm=tenon_length_mm,
        shoulderMm=shoulder_mm,
        tenonCornerFit=tenon_corner_fit,
        tenonCutMethod=tenon_cut_method,
        edgeProfile=edge_profile,
        edgeRadiusMm=edge_radius_mm,
        stopMarginMm=stop_margin_mm,
        tabletopClips=tabletop_clips,
        cncBedMm=cnc_bed_mm,
        stockLengthMm=stock_length_mm,
        clearanceMm=clearance_mm,
        apply=apply or None,
        placement=placement,
    )
    # Manifold booleans per joint on the tab's main thread: seconds for a table.
    result = await get_conn(Ph).send("BREAKDOWN_JOINERY", payload, timeout=300.0)
    # Each CNC setup carries its whole program; most callers want the plan.
    if not include_gcode and isinstance(result, dict):
        for setup in result.get("cncSetups") or []:
            if isinstance(setup, dict):
                setup.pop("gcode", None)
    return result

@mcp.tool(description=get_doc(physics_docs, "physics_build_brickwork", (
    "Lay a Mesh body (or the whole scene) in brick, course by course: bricks to buy, cuts, mortar "
    "and lintels, or toy bricks by size. standard_id 'uk' | 'us_modular' | 'eu_nf' | 'au' | 'mini_6' | "
    "'mini_12' | 'toy'; bond 'stretcher' | 'english' | 'flemish' | 'stack'; toy_inventory {'2x4': 40, '2x2': None}; "
    "placement 'beside' | 'replace' | 'none' (count only)."
)))
async def physics_build_brickwork(
    body_id: str | None = None,
    standard_id: str | None = None,
    bond: str | None = None,
    joint_mm: float | None = None,
    wastage_pct: float | None = None,
    toy_sizes: list[str] | None = None,
    toy_inventory: dict[str, int | None] | None = None,
    hollow_studs: int | None = None,
    placement: str = "beside",
    include_mortar: bool | None = None,
) -> Any:
    payload = compact_dict(
        bodyId=body_id,
        standardId=standard_id,
        bond=bond,
        jointMm=joint_mm,
        wastagePct=wastage_pct,
        toySizes=toy_sizes,
        toyInventory=toy_inventory,
        hollowStuds=hollow_studs,
        placement=placement,
        includeMortar=include_mortar,
    )
    # Laid in a worker; a house is seconds, and settling thousands of bricks into the scene more.
    return await get_conn(Ph).send("BUILD_BRICKWORK", payload, timeout=180.0)

@mcp.tool(description=get_doc(physics_docs, "physics_export_machining", (
    "Export the current Mesh scene as a CNC machining program (G-code and setup sheets) for the "
    "given number of setups. Returns a summary, any warnings, and the list of files produced — "
    "NOT their contents. Pass out_dir to actually get the files: each is written there and the "
    "returned path tells you where. Without out_dir you only learn the names and sizes. "
    "The stock is the bench board, set with physics_set_environment."
)))
async def physics_export_machining(
    sides: int = 1,
    tool_dia_mm: float = 3.0,
    roughing_tool_dia_mm: float | None = None,
    finishing_tool_dia_mm: float | None = None,
    material: str = "aluminium",
    finishing_tool_type: str = "flat",
    finishing_v_bit_angle_deg: float | None = None,
    finishing_strategy: str | None = None,
    roughing_enabled: bool | None = None,
    finishing_enabled: bool | None = None,
    setups: str | int | list[str] | None = None,
    up: str | None = None,
    auto_orient: bool | None = None,
    max_setups: int | None = None,
    tab_count: int | None = None,
    registration_pins: bool | None = None,
    pin_dia_mm: float | None = None,
    clearance_mm: float | None = None,
    tool_stickout_mm: float | None = None,
    finishing_flute_length_mm: float | None = None,
    finishing_shank_dia_mm: float | None = None,
    tool_body_clearance: bool | None = None,
    master_id: str | None = None,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        sides=sides,
        # The part to machine, comma-separated for several; default every body.
        masterId=master_id,
        # 'auto', 1, 2, or faces as '+z,+x,-x'; when given it plans the setups instead of sides.
        setups=setups,
        up=up,
        autoOrient=auto_orient,
        maxSetups=max_setups,
        tabCount=tab_count,
        registrationPins=registration_pins,
        pinDiaMm=pin_dia_mm,
        clearanceMm=clearance_mm,
        toolStickoutMm=tool_stickout_mm,
        finishingFluteLengthMm=finishing_flute_length_mm,
        finishingShankDiaMm=finishing_shank_dia_mm,
        toolBodyClearance=tool_body_clearance,
        toolDiaMm=tool_dia_mm,
        roughingToolDiaMm=roughing_tool_dia_mm,
        finishingToolDiaMm=finishing_tool_dia_mm,
        material=material,
        finishingToolType=finishing_tool_type,
        finishingVBitAngleDeg=finishing_v_bit_angle_deg,
        finishingStrategy=finishing_strategy,
        roughingEnabled=roughing_enabled,
        finishingEnabled=finishing_enabled,
        includeFiles=out_dir is not None,
    )
    result = await get_conn(Ph).send("EXPORT_MACHINING", payload, timeout=180.0)
    return _deliver_export(result, out_dir)

@mcp.tool(description=get_doc(physics_docs, "physics_export_relief", (
    "Plan a relief carve of the current Mesh scene as the Relief Carve dialog would — including "
    "optional cut-through with holding tabs (`cut_through_mm`, `holding_tabs`) to cut the part out "
    "of the board — and report the roughing/finishing split, the estimate and the tool-change line. "
    "Uses the dialog's last settings unless told otherwise. Carves master_id (comma-separated for "
    "several), else every body. The stock is the bench board, set with physics_set_environment. "
    "Pass out_dir to get relief-carve.nc written there."
)))
async def physics_export_relief(
    roughing_tool_dia_mm: float | None = None,
    finishing_tool_dia_mm: float | None = None,
    finishing_tool_type: str | None = None,
    finishing_v_bit_angle_deg: float | None = None,
    carve_depth_mm: float | None = None,
    material: str | None = None,
    roughing_strategy: str | None = None,
    roughing_enabled: bool | None = None,
    vertical_scale_mode: str | None = None,
    vertical_exaggeration: float | None = None,
    fit_mode: str | None = None,
    background_mode: str | None = None,
    cut_through_mm: float | None = None,
    holding_tabs: bool | None = None,
    tab_height_mm: float | None = None,
    tab_width_mm: float | None = None,
    finishing_flute_length_mm: float | None = None,
    finishing_shank_dia_mm: float | None = None,
    tool_body_clearance: bool | None = None,
    master_id: str | None = None,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        verticalScaleMode=vertical_scale_mode,
        verticalExaggeration=vertical_exaggeration,
        fitMode=fit_mode,
        backgroundMode=background_mode,
        cutThroughMm=cut_through_mm,
        holdingTabs=holding_tabs,
        tabHeightMm=tab_height_mm,
        tabWidthMm=tab_width_mm,
        finishingFluteLengthMm=finishing_flute_length_mm,
        finishingShankDiaMm=finishing_shank_dia_mm,
        toolBodyClearance=tool_body_clearance,
        roughingToolDiaMm=roughing_tool_dia_mm,
        finishingToolDiaMm=finishing_tool_dia_mm,
        finishingToolType=finishing_tool_type,
        finishingVBitAngleDeg=finishing_v_bit_angle_deg,
        carveDepthMm=carve_depth_mm,
        material=material,
        roughingStrategy=roughing_strategy,
        roughingEnabled=roughing_enabled,
        masterId=master_id,
        includeFiles=out_dir is not None,
    )
    # Planning samples the model and machines the whole surface twice over on
    # the tab's export worker; a big relief at a fine stepover takes a while.
    result = await get_conn(Ph).send("EXPORT_RELIEF", payload, timeout=300.0)
    return _deliver_export(result, out_dir, extra_keys=("optionsFrom",))

@mcp.tool(description=get_doc(physics_docs, "physics_export_cut", (
    "Lay the Mesh scene out flat as SVG, as the bottom bar's Etch button and the 2D dialogs do: "
    "kind 'panels' (flat panels with joints, nested, kerf or dogbones for the machine), 'contour' "
    "(stacked slices of the bench stock) or 'unfold' (a net to fold or sew). to_etch=True sends it "
    "straight to the open Etch tab with its name, material, stock thickness and machine; out_dir writes the .svg."
)))
async def physics_export_cut(
    kind: str = "panels",
    master_id: str | None = None,
    include_children: bool | None = None,
    machine: str | None = None,
    joint_mode: str | None = None,
    bit_diameter_mm: float | None = None,
    corner_relief: str | None = None,
    sheet_mode: str | None = None,
    sheet_preset: str | None = None,
    group_by_color: bool | None = None,
    one_part_per_sheet: bool | None = None,
    split_sheets: bool | None = None,
    thickness_mm: float | None = None,
    bend_radius_mm: float | None = None,
    k_factor: float | None = None,
    scale_factor: float | None = None,
    tab_width_mm: float | None = None,
    seam_allowance_mm: float | None = None,
    stitch_pitch_mm: float | None = None,
    hem_allowance_mm: float | None = None,
    edge_allowance_mm: dict[str, float] | None = None,
    fold: bool | None = None,
    fabric_width_mm: float | None = None,
    sizes: bool | str | list[str] | None = None,
    to_etch: bool = False,
    out_dir: str | None = None,
) -> Any:
    payload = compact_dict(
        kind=kind,
        masterId=master_id,
        includeChildren=include_children,
        machine=machine,
        jointMode=joint_mode,
        bitDiameterMm=bit_diameter_mm,
        cornerRelief=corner_relief,
        sheetMode=sheet_mode,
        sheetPreset=sheet_preset,
        groupByColor=group_by_color,
        onePartPerSheet=one_part_per_sheet,
        splitSheets=split_sheets,
        thicknessMm=thickness_mm,
        bendRadiusMm=bend_radius_mm,
        kFactor=k_factor,
        scaleFactor=scale_factor,
        tabWidthMm=tab_width_mm,
        seamAllowanceMm=seam_allowance_mm,
        stitchPitchMm=stitch_pitch_mm,
        hemAllowanceMm=hem_allowance_mm,
        edgeAllowanceMm=edge_allowance_mm,
        fold=fold,
        fabricWidthMm=fabric_width_mm,
        sizes=sizes,
        # The bytes come back when they are kept: on disk, or handed to Etch.
        includeFiles=True if (out_dir is not None or to_etch) else False,
    )
    result = await get_conn(Ph).send("EXPORT_CUT", payload, timeout=180.0)
    etch_reply: dict | None = None
    if to_etch and isinstance(result, dict) and result.get("ok") is not False:
        files = result.get("files") or []
        svg = ""
        if files and files[0].get("base64"):
            svg = base64.b64decode(files[0]["base64"]).decode("utf-8", errors="replace")
        meta = result.get("etch") or {}
        # Mesh to Etch through this server, never through the agent: a
        # nested layout is far more SVG than is worth reading.
        try:
            sent = await get_conn(Et).send("SET_SVG", compact_dict(
                svg=svg,
                name=meta.get("name"),
                thicknessMm=meta.get("thicknessMm"),
                machine=meta.get("machine"),
                material=meta.get("material"),
                sheets=meta.get("sheets"),
                trueSize=True,
            ), timeout=60.0)
            etch_reply = {"sent": bool(isinstance(sent, dict) and sent.get("ok")), **(sent if isinstance(sent, dict) else {})}
        except Exception as e:  # no Etch tab, most often
            etch_reply = {"sent": False, "error": f"Could not reach Etch ({e}). Open Etch in a tab and try again, or pass out_dir for the .svg."}
    delivered = _deliver_export(result, out_dir)
    if isinstance(result, dict):
        for key in ("kind", "machine", "cut"):
            if key in result:
                delivered[key] = result[key]
    if etch_reply is not None:
        delivered["etch"] = etch_reply
        if etch_reply.get("sent"):
            # It is in Etch; "ask again with out_dir" is only for a file.
            delivered.pop("note", None)
    return delivered

@mcp.tool(description=get_doc(physics_docs, "physics_check_dfm", (
    "Will it make? The editor's DFM check of master_id (default every body) for process 'print', "
    "'cnc' or 'cast' (default: the bench's machine): walls too thin, overhangs, undercuts, draft, "
    "sections a casting will not keep, with severity, fix and position in mm."
)))
async def physics_check_dfm(
    process: str | None = None,
    master_id: str | None = None,
    cast_material: str | None = None,
    bed_mm: list[float] | None = None,
    include_children: bool | None = None,
) -> Any:
    return await get_conn(Ph).send("CHECK_DFM", compact_dict(
        process=process,
        masterId=master_id,
        castMaterial=cast_material,
        bedMm=bed_mm,
        includeChildren=include_children,
    ), timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_add_simulation", (
    "Cut a relief, machining, laser, contour, mold, or mold cast job back out and add the result to "
    "the Mesh scene as a body, beside the model or laid over it. kind='mold' adds the generated 3D mold "
    "to the scene; kind='mold_cast' simulates what would be cast from a mold (either an existing mold body "
    "via body_id or a newly generated mold for the scene) and adds the cast body to the scene. Returns its name and volumes."
)))
async def physics_add_simulation(
    kind: str,
    placement: str = "beside",
    body_id: str | None = None,
    mold_type: str | None = None,
    allow_undercuts: bool | None = None,
    trim_channels: bool | None = None,
    orient_upright: bool | None = None,
    air_aware: bool | None = None,
    roughing_tool_dia_mm: float | None = None,
    finishing_tool_dia_mm: float | None = None,
    finishing_tool_type: str | None = None,
    finishing_v_bit_angle_deg: float | None = None,
    roughing_strategy: str | None = None,
    roughing_enabled: bool | None = None,
    carve_depth_mm: float | None = None,
    material: str | None = None,
    sides: int | None = None,
    setups: str | int | list[str] | None = None,
    stage: str | int | None = None,
    clearance_mm: float | None = None,
    tool_stickout_mm: float | None = None,
    finishing_flute_length_mm: float | None = None,
    finishing_shank_dia_mm: float | None = None,
    tool_body_clearance: bool | None = None,
    cut_through_mm: float | None = None,
    holding_tabs: bool | None = None,
    tab_height_mm: float | None = None,
    tab_width_mm: float | None = None,
    tool_dia_mm: float | None = None,
    material_thickness_mm: float | None = None,
    machine: str | None = None,
    bit_dia_mm: float | None = None,
    vertical_scale_mode: str | None = None,
    vertical_exaggeration: float | None = None,
    fit_mode: str | None = None,
    background_mode: str | None = None,
    pour_direction: str | None = None,
    fill_mm: float | None = None,
    dissolvable_liner: bool | None = None,
    liner_skin_mm: float | None = None,
    liner_material: str | None = None,
    liner_construction: str | None = None,
    seal_ridge: bool | None = None,
    thin_gaps: str | None = None,
    cast_material: str | None = None,
    wall_mm: float | None = None,
    floor_mm: float | None = None,
    block_shape: str | None = None,
    high_fidelity: bool | None = None,
    cavity_depth_mm: float | None = None,
    pull_direction: str | None = None,
    pin_dia_mm: float | None = None,
    pin_height_mm: float | None = None,
    pin_tolerance_mm: float | None = None,
    include_sprue: bool | None = None,
    sprue_top_dia_mm: float | None = None,
    sprue_bottom_dia_mm: float | None = None,
    sprue_feed: str | None = None,
    sprue_at_mm: list[float] | None = None,
    sprue_dia_mm: float | None = None,
    riser_dia_mm: float | None = None,
    riser_at_mm: list[float] | None = None,
    add_riser: bool | None = None,
    riser_type: str | None = None,
    pouring_cup: bool | None = None,
    parting_from_base_mm: float | str | None = None,
    include_vents: bool | None = None,
    vent_dia_mm: float | None = None,
    max_vents: int | None = None,
    base_mm: float | None = None,
    groove_mm: float | None = None,
    freeboard_mm: float | None = None,
    rim_mm: float | None = None,
    include_pry_notches: bool | None = None,
    separable: bool | None = None,
    master_id: str | None = None,
    include_children: bool | None = None,
    method: str | None = None,
    silicone: str | None = None,
    split_sleeve: bool | None = None,
    cover_mm: float | None = None,
    silicone_budget_g: float | None = None,
    shape: str | None = None,
    hole: str | None = None,
    hole_dia_mm: float | None = None,
    hole_at_mm: list[float] | None = None,
    draft_deg: float | None = None,
    draft_mode: str | None = None,
    shrink_percent: float | None = None,
    add_gating: bool | None = None,
    cope_drag_height_mm: float | None = None,
    sheet_mode: str | None = None,
    bend_radius_mm: float | None = None,
    k_factor: float | None = None,
    scale_factor: float | None = None,
    pipe_standard_id: str | None = None,
    with_ids: list[str] | None = None,
    joint_mode: str | None = None,
    tenon_corner_fit: str | None = None,
    cutter_dia_mm: float | None = None,
    tenon_length_mm: float | None = None,
    shoulder_mm: float | None = None,
    max_board_width_mm: float | None = None,
    stock_length_mm: float | None = None,
    tabletop_clips: bool | None = None,
    cnc_bed_mm: list[float] | None = None,
    out_dir: str | None = None,
) -> Any:
    """Cut a relief, machining, laser, contour, sheet, tube, timber, mold, or mold cast job and add the result to the Mesh scene.

    Supported kinds:
    - 'relief': Relief carve simulation
    - 'machining': Multi-sided solid machining simulation
    - 'laser': Laser cut / nested sheet parts
    - 'contour': Stacked contour sheet slice simulation
    - 'sheet': A Sheet Unfold net folded back up along its own lines, measured against the model
    - 'tube': The pipe frame made from its cut list, every tube seated hub to hub
    - 'timber': A Timber Breakdown frame: mortising programs milled, tenons fitted into them
    - 'mold': Adds the generated 3D mold to the scene
    - 'mold_cast': Simulates what would be cast from a mold — either an existing mold body via `body_id`
      or a newly generated mold for the scene — and adds the cast body to the scene.

    Args:
        kind: 'relief', 'machining', 'laser', 'contour', 'sheet', 'tube', 'timber', 'mold', or 'mold_cast'
        placement: 'beside' or 'overlay'
        stage: For kind='machining': one step instead of the finished part, 0 the stock (pins bored), k the block after setups 1 to k stood as it is for setup k, or 'all' for every step not yet in the scene
        body_id: Optional mold body ID when kind='mold_cast' to simulate what would be cast from an existing mold body
        master_id: The part to cut, carve, slice or mold, comma-separated for several (default: every body). For kind 'relief', 'machining', 'laser', 'contour', 'tube', 'mold', and 'mold_cast' without body_id
        include_children: When False with master_id, simulate only the named body(ies) without pulling in unrequested child subtrees (default True)
        method: For kind='mold_cast', not with body_id: 'rigid' (default, a printed mold), 'silicone' (pour box, silicone poured, mold turned over and vented, material poured), 'sand' or 'lost-pla' (pattern in its flask, metal poured): the whole job to the finished piece
        silicone, split_sleeve, cover_mm, silicone_budget_g, shape: For method='silicone': 'platinum' (default) or 'tin' silicone, separable split sleeve (default True), silicone cover thickness (mm), silicone budget (g), and sleeve shape ('fit', 'round', 'box')
        hole, hole_dia_mm, hole_at_mm: For method='silicone': a hole through the silicone, as physics_make_pour_box takes them; 'pour' pours through it
        draft_deg: For method 'sand' or 'lost-pla': draft on the printed pattern (default 2 for sand, 0 for lost PLA). For kind='mold' and the rigid mold_cast: draft on the cavity walls (default the Mold dialog's, else 0)
        draft_mode: For the rigid mold: 'remove' (default: the opening keeps its size, the casting loses the taper), 'add' (the bottom keeps its size, the casting gains it) or 'centre' (each wall pivots at mid-height)
        shrink_percent: For method 'sand' or 'lost-pla': the shrink allowance in place of the metal's own
        mold_type: 'auto' (default: simplest mold that keeps the part), 'clamshell' or 'open', for kind='mold' or 'mold_cast'
        trim_channels: For kind='mold_cast', whether to trim sprue/vent runner stubs
        orient_upright: For kind='mold_cast', whether to stand an inverted open-mold casting upright with its flat poured base on Z = 0 (default True)
        air_aware: For kind='mold_cast', whether to simulate trapped air pockets and capillary rise limits during pouring (default True, False when pouring degassed silicone into a pour box)
        pour_direction: For kind='mold_cast' with body_id: the side poured from, '+z', '-z', '+x', '-x', '+y', '-y' (default: the best side)
        fill_mm: For kind='mold_cast' with body_id: fill depth in mm (default: to the rim, or to the fill line of an upright pour box among the bodies)
        dissolvable_liner: For kind='mold': a rigid shell with a dissolvable liner (two-material 3MF; liner_material picks the filaments)
        wall_mm, floor_mm: For the rigid mold: the block's wall round the part (default 10) and the slab behind the cavity (default 5), mm. clearance_mm is machining's, not the mold's
        block_shape: For the rigid mold: 'box' (default, the bounding box plus the wall) or 'fit' (the part's outline plus the wall, pins and notches moved onto it; far less filament round a round part)
        high_fidelity: For the rigid mold: sample the cavity twice as fine, for a fine nozzle (truer walls, four times the triangles). Unset follows the app's High Fidelity switch
        cavity_depth_mm, pull_direction: For the rigid mold: cavity depth (0 = the part's), and the axis it opens along ('auto', '+z', '-z', '+x', '-x', '+y', '-y')
        pin_dia_mm, pin_height_mm, pin_tolerance_mm: For a clamshell: the registration pins (default 6, 4, 0.25)
        include_sprue, sprue_top_dia_mm, sprue_bottom_dia_mm, sprue_feed, include_vents, vent_dia_mm, include_pry_notches: For the rigid mold: the pour sprue (default on; a 16 mm funnel in the lid and a 6 mm neck, never under what the cast material passes), filled from 'bottom' (default: down the wall and along the floor into the lowest point) or 'top', air vents at every high point (on, 4 mm, never under what a bubble of the cast material rises through once printed) and pry notches (on). The reply's `features` says where each is
        separable: For an unlined rigid mold (kind='mold'): splits an open mold across the middle of its long edges with a labyrinth seal and 2 sliding C-clips, or adds 45°-printable clamping flanges and 2 sliding C-clips to a two-part clamshell (default false)
        liner_skin_mm: Liner between the casting and the shell, mm (default 1.2)
        liner_material: The lined mold's filaments: 'pla_pva' (default), 'pla_bvoh' (dissolves faster), 'petg_pva', 'abs_hips' or 'asa_hips' (d-limonene) or 'pla_pvb' (isopropyl alcohol); the last three take water-based casts
        liner_construction: The lined mold as 'combined' (default: shell and liner in one two-filament print) or 'insert' (single-filament prints: a reusable holder per half and a soluble insert that sits in it, open to the solvent on every side once the holder is off; an insert that would hang liner over the casting as it prints comes cut into stacked pieces, so no slicer support goes in the cavity)
        seal_ridge: For a lined clamshell: a tongue on the lid's shell and a groove in the cavity half's round the liner, so the seam needs no tape (default on)
        thin_gaps: For kind='mold': gaps in the casting thinner than the printer (set in Mesh's bottom bar) can line: 'leave' (default, a warning names them), 'close' (filled with casting) or 'fix' (the part trimmed back until they print)
        cast_material: 'epoxy' (default), 'polyurethane', 'platinum' or 'tin' (silicone = platinum), 'wax', 'chocolate', 'water', 'plaster', 'concrete', 'jesmonite'; water-based ones are refused with water-soluble liners, water (ice) and chocolate are refused with any liner, and metals are always refused. With body_id the reply adds the pour's weight in it
        sheet_mode, bend_radius_mm, k_factor, scale_factor: For kind='sheet': 'papercraft' (default), 'sheet_metal' or 'soft_goods', and the bend the brake makes (material_thickness_mm is the sheet)
        pipe_standard_id: For kind='tube': the pipe, default 'pvc_sch40_3_4'
        with_ids, joint_mode, tenon_corner_fit, cutter_dia_mm, tenon_length_mm, shoulder_mm, max_board_width_mm, stock_length_mm, tabletop_clips, cnc_bed_mm: For kind='timber', with body_id and clearance_mm: the parts and the joinery
        out_dir: Where to write kind='mold' print files (the lined mold's .3mf or the unlined/separable mold's casting-mold.stl)
    """
    payload = compact_dict(
        kind=kind,
        verticalScaleMode=vertical_scale_mode,
        verticalExaggeration=vertical_exaggeration,
        fitMode=fit_mode,
        backgroundMode=background_mode,
        placement=placement,
        bodyId=body_id,
        moldType=mold_type,
        allowUndercuts=allow_undercuts,
        trimChannels=trim_channels,
        orientUpright=orient_upright,
        airAware=air_aware,
        roughingToolDiaMm=roughing_tool_dia_mm,
        finishingToolDiaMm=finishing_tool_dia_mm,
        finishingToolType=finishing_tool_type,
        finishingVBitAngleDeg=finishing_v_bit_angle_deg,
        roughingStrategy=roughing_strategy,
        roughingEnabled=roughing_enabled,
        carveDepthMm=carve_depth_mm,
        material=material,
        sides=sides,
        setups=setups,
        stage=stage,
        clearanceMm=clearance_mm,
        toolStickoutMm=tool_stickout_mm,
        finishingFluteLengthMm=finishing_flute_length_mm,
        finishingShankDiaMm=finishing_shank_dia_mm,
        toolBodyClearance=tool_body_clearance,
        cutThroughMm=cut_through_mm,
        holdingTabs=holding_tabs,
        tabHeightMm=tab_height_mm,
        tabWidthMm=tab_width_mm,
        toolDiaMm=tool_dia_mm,
        materialThicknessMm=material_thickness_mm,
        machine=machine,
        bitDiaMm=bit_dia_mm,
        pourDirection=pour_direction,
        fillMm=fill_mm,
        dissolvableLiner=dissolvable_liner,
        linerSkinMm=liner_skin_mm,
        linerMaterial=liner_material,
        linerConstruction=liner_construction,
        sealRidge=seal_ridge,
        thinGaps=thin_gaps,
        castMaterial=cast_material,
        wallMm=wall_mm,
        floorMm=floor_mm,
        blockShape=block_shape,
        highFidelity=high_fidelity,
        cavityDepthMm=cavity_depth_mm,
        pullDirection=pull_direction,
        pinDiaMm=pin_dia_mm,
        pinHeightMm=pin_height_mm,
        pinToleranceMm=pin_tolerance_mm,
        includeSprue=include_sprue,
        sprueTopDiaMm=sprue_top_dia_mm,
        sprueBottomDiaMm=sprue_bottom_dia_mm,
        sprueFeed=sprue_feed,
        sprueAtMm=sprue_at_mm,
        sprueDiaMm=sprue_dia_mm,
        riserDiaMm=riser_dia_mm,
        riserAtMm=riser_at_mm,
        addRiser=add_riser,
        riserType=riser_type,
        pouringCup=pouring_cup,
        partingFromBaseMm=parting_from_base_mm,
        includeVents=include_vents,
        ventDiaMm=vent_dia_mm,
        maxVents=max_vents,
        baseMm=base_mm,
        grooveMm=groove_mm,
        freeboardMm=freeboard_mm,
        rimMm=rim_mm,
        includePryNotches=include_pry_notches,
        separable=separable,
        masterId=master_id,
        includeChildren=include_children,
        method=method,
        silicone=silicone,
        splitSleeve=split_sleeve,
        coverMm=cover_mm,
        siliconeBudgetG=silicone_budget_g,
        shape=shape,
        hole=hole,
        holeDiaMm=hole_dia_mm,
        holeAtMm=hole_at_mm,
        draftDeg=draft_deg,
        draftMode=draft_mode,
        shrinkPercent=shrink_percent,
        addGating=add_gating,
        copeDragHeightMm=cope_drag_height_mm,
        sheetMode=sheet_mode,
        bendRadiusMm=bend_radius_mm,
        kFactor=k_factor,
        scaleFactor=scale_factor,
        pipeStandardId=pipe_standard_id,
        withIds=with_ids,
        jointMode=joint_mode,
        tenonCornerFit=tenon_corner_fit,
        cutterDiaMm=cutter_dia_mm,
        tenonLengthMm=tenon_length_mm,
        shoulderMm=shoulder_mm,
        maxBoardWidthMm=max_board_width_mm,
        stockLengthMm=stock_length_mm,
        tabletopClips=tabletop_clips,
        cncBedMm=cnc_bed_mm,
        includeFiles=out_dir is not None,
    )
    # Plans the job, then cuts it out of the stock on the tab's export worker.
    result = await get_conn(Ph).send("ADD_SIMULATION", payload, timeout=300.0)
    # A lined mold hands back its 3MF. The bytes go to disk, never to the agent;
    # the rest of the reply stays as it was.
    if isinstance(result, dict) and result.get("files"):
        result["files"] = _deliver_export(
            {"files": result["files"]}, out_dir
        )["files"]
    return result

# ── PhysBox: Volt (Circuit) Tools ─────────────────────────────────────────────

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_state", "Return PhysBox: Volt state"))
async def circuit_get_state() -> Any:
    return await get_conn(C).send("GET_STATE")

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_components", "Get components list"))
async def circuit_get_components() -> Any:
    return await get_conn(C).send("GET_COMPONENTS")

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_edges", "Get wires/edges list"))
async def circuit_get_edges() -> Any:
    return await get_conn(C).send("GET_EDGES")

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_summary", "Return lightweight circuit summary"))
async def circuit_get_summary() -> Any:
    return await get_conn(C).send("GET_SUMMARY")

@mcp.tool(description=get_doc(circuit_docs, "circuit_run_sim", "Run SPICE simulation"))
async def circuit_run_sim(
    analysis: str | None = None,
    domain: str | None = None,
    simLength: float | None = None,
    simResolution: str | None = None,
    sourceNodeId: str | None = None,
    outputNet: str | None = None,
    fStart: float | None = None,
    fStop: float | None = None,
    pointsPerDecade: int | None = None,
    nodeId: str | None = None,
    param: str | None = None,
    start: float | None = None,
    stop: float | None = None,
    steps: int | None = None,
    scale: str | None = None,
    values: list[float] | None = None,
    valuesList: str | list[float] | None = None,
) -> Any:
    payload = compact_dict(
        analysis=analysis,
        domain=domain,
        simLength=simLength,
        simResolution=simResolution,
        sourceNodeId=sourceNodeId,
        outputNet=outputNet,
        fStart=fStart,
        fStop=fStop,
        pointsPerDecade=pointsPerDecade,
        nodeId=nodeId,
        param=param,
        start=start,
        stop=stop,
        steps=steps,
        scale=scale,
        values=values,
        valuesList=valuesList,
    )
    return await get_conn(C).send("RUN_SIM", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_stop_sim", "Stop SPICE simulation"))
async def circuit_stop_sim() -> Any:
    return await get_conn(C).send("STOP_SIM")

@mcp.tool(description=get_doc(circuit_docs, "circuit_toggle_probe", "Toggle probe mode"))
async def circuit_toggle_probe() -> Any:
    return await get_conn(C).send("TOGGLE_PROBE")

@mcp.tool(description=get_doc(circuit_docs, "circuit_list_presets", "List built-in and user circuit presets"))
async def circuit_list_presets() -> Any:
    return await get_conn(C).send("LIST_PRESETS")

@mcp.tool(description=get_doc(circuit_docs, "circuit_load_preset", "Load Volt preset"))
async def circuit_load_preset(preset: str) -> Any:
    return await get_conn(C).send("LOAD_PRESET", {"preset": preset})

@mcp.tool(description=get_doc(circuit_docs, "circuit_save_preset", "Save active circuit canvas as user preset"))
async def circuit_save_preset(name: str, noteCard: str | None = None, recommendedSimLength: float | None = None) -> Any:
    payload = compact_dict(name=name, noteCard=noteCard, recommendedSimLength=recommendedSimLength)
    return await get_conn(C).send("SAVE_PRESET", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_delete_preset", "Delete user circuit preset by key"))
async def circuit_delete_preset(key: str) -> Any:
    return await get_conn(C).send("DELETE_PRESET", {"key": key})

@mcp.tool(description=get_doc(circuit_docs, "circuit_set_nodes", "Set circuit components"))
async def circuit_set_nodes(nodes: list[Any]) -> Any:
    return await get_conn(C).send("SET_NODES", {"nodes": nodes})

@mcp.tool(description=get_doc(circuit_docs, "circuit_set_edges", "Set circuit wires"))
async def circuit_set_edges(edges: list[Any]) -> Any:
    return await get_conn(C).send("SET_EDGES", {"edges": edges})

@mcp.tool(description=get_doc(circuit_docs, "circuit_set_circuit", "Set both components and wires and optionally run SPICE simulation"))
async def circuit_set_circuit(
    nodes: list[Any],
    edges: list[Any],
    runSim: bool = True,
    simLength: float | None = None,
    simResolution: str | None = None,
) -> Any:
    payload = compact_dict(
        nodes=nodes,
        edges=edges,
        runSim=runSim,
        simLength=simLength,
        simResolution=simResolution,
    )
    return await get_conn(C).send("SET_CIRCUIT", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_validate_circuit", "Validate circuit nodes and wire connections for missing nodes or ground errors."))
async def circuit_validate_circuit(nodes: list[Any] | None = None, edges: list[Any] | None = None) -> Any:
    payload = compact_dict(nodes=nodes, edges=edges)
    return await get_conn(C).send("VALIDATE_CIRCUIT", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_schema", "Return PhysBox: Volt schema"))
async def circuit_get_schema() -> Any:
    return get_reference_docs(circuit_docs)

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_waveforms", "Return component waveforms"))
async def circuit_get_waveforms(
    maxPoints: int | None = None,
    nodeIds: list[str] | None = None,
    tStart: float | None = None,
    tEnd: float | None = None,
    envelope: bool | None = None,
) -> Any:
    payload = compact_dict(maxPoints=maxPoints, nodeIds=nodeIds, tStart=tStart, tEnd=tEnd, envelope=envelope)
    return await get_conn(C).send("GET_WAVEFORMS", payload or None)

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_history", "Return simulation waveform history"))
async def circuit_get_history(
    maxPoints: int | None = None,
    nodeIds: list[str] | None = None,
    tStart: float | None = None,
    tEnd: float | None = None,
    envelope: bool | None = None,
) -> Any:
    payload = compact_dict(maxPoints=maxPoints, nodeIds=nodeIds, tStart=tStart, tEnd=tEnd, envelope=envelope)
    return await get_conn(C).send("GET_HISTORY", payload or None)

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_screenshot", "Capture current rendered frame of circuit canvas as a PNG image."))
async def circuit_get_screenshot() -> Any:
    result = await get_conn(C).send("SCREENSHOT")
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else "Unknown error"
        raise RuntimeError(f"Screenshot failed: {error}")
    data_url = result.get("dataUrl", "")
    if "," not in data_url:
        raise ValueError("Invalid image data URL returned from simulator")
    b64 = data_url.split(",", 1)[1]
    return Image(data=base64.b64decode(b64), format="png")

@mcp.tool(description=get_doc(circuit_docs, "circuit_upload_audio", "Upload audio samples to a microphone node."))
async def circuit_upload_audio(
    nodeId: str,
    values: list[float] | None = None,
    sampleRate: float = 8000.0,
    pwlData: list[dict] | None = None
) -> Any:
    payload = compact_dict(
        nodeId=nodeId,
        values=values,
        sampleRate=sampleRate,
        pwlData=pwlData
    )
    return await get_conn(C).send("UPLOAD_AUDIO", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_download_audio", "Download audio waveforms from a speaker node."))
async def circuit_download_audio(
    nodeId: str,
    sampleRate: float = 8000.0,
    acCouple: bool | None = None,
    normalize: bool | None = None,
    voltageScale: float | None = None
) -> Any:
    payload = compact_dict(
        nodeId=nodeId,
        sampleRate=sampleRate,
        acCouple=acCouple,
        normalize=normalize,
        voltageScale=voltageScale
    )
    return await get_conn(C).send("GET_SPEAKER_AUDIO", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_reset", "Reset the simulation to t=0"))
async def circuit_reset() -> Any:
    return await get_conn(C).send("RESET")

@mcp.tool(description=get_doc(circuit_docs, "circuit_update_component", "Update one component in place"))
async def circuit_update_component(id: str, updates: dict) -> Any:
    # Sent as nodeId, not id: the envelope already owns "id", and a payload key
    # of the same name is exactly what used to collide with it.
    return await get_conn(C).send("UPDATE_COMPONENT", {"nodeId": id, "updates": updates})

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_pcb_layout", "Place and route the board, and return what came out"))
async def circuit_get_pcb_layout(
    includePads: bool = False,
    includeTraces: bool = False,
    component: str | None = None,
    options: dict | None = None,
) -> Any:
    payload: dict[str, Any] = {"includePads": includePads, "includeTraces": includeTraces}
    if component:
        payload["component"] = component
    if options:
        payload["options"] = options
    return await get_conn(C).send("GET_PCB_LAYOUT", payload, timeout=120.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_pcb_preview", "Render the laid-out board as a PNG, from either face"))
async def circuit_get_pcb_preview(
    view: str = "copper",
    padNumbers: bool = True,
    pxPerMm: float = 12,
    options: dict | None = None,
) -> Any:
    payload: dict[str, Any] = {"view": view, "padNumbers": padNumbers, "pxPerMm": pxPerMm}
    if options:
        payload["options"] = options
    result = await get_conn(C).send("GET_PCB_PREVIEW", payload, timeout=120.0)
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else "Unknown error"
        raise RuntimeError(f"PCB preview failed: {error}")
    data_url = result.get("dataUrl", "")
    if "," not in data_url:
        raise ValueError("Invalid image data URL returned from Volt")
    b64 = data_url.split(",", 1)[1]
    return Image(data=base64.b64decode(b64), format="png")

@mcp.tool(description=get_doc(circuit_docs, "circuit_delete_component", "Delete components and the wires attached to them"))
async def circuit_delete_component(id: str | list[str]) -> Any:
    # Sent as nodeIds, not id: the envelope already owns "id", the same
    # collision circuit_update_component works around.
    ids = id if isinstance(id, list) else [id]
    return await get_conn(C).send("DELETE_COMPONENT", {"nodeIds": ids})

@mcp.tool(description=get_doc(circuit_docs, "circuit_define_mcu", "Define an MCU's pins, package geometry and program"))
async def circuit_define_mcu(
    nodeId: str,
    presetKey: str | None = None,
    pins: list[Any] | None = None,
    geometry: dict[str, Any] | None = None,
    code: str | None = None,
    label: str | None = None,
) -> Any:
    # Only the arguments actually given are forwarded: Volt reads an absent
    # `pins` as "keep what the part has" and an empty list as "a part with no
    # pins", which it refuses. Sending None for everything unset would turn
    # every omitted argument into the second of those.
    payload: dict[str, Any] = {"nodeId": nodeId}
    for key, value in (
        ("presetKey", presetKey),
        ("pins", pins),
        ("geometry", geometry),
        ("code", code),
        ("label", label),
    ):
        if value is not None:
            payload[key] = value
    return await get_conn(C).send("DEFINE_MCU", payload)

@mcp.tool(description=get_doc(circuit_docs, "circuit_list_mcu_presets", "List the built-in MCU presets"))
async def circuit_list_mcu_presets() -> Any:
    return await get_conn(C).send("LIST_MCU_PRESETS")

# ── Volt: the machine ─────────────────────────────────────────────────────────
#
# Driving the CNC that mills the board, not just designing it.
#
# Everything that can move an axis is refused by the app unless the person at the
# machine has armed it — a click in Volt's own UI, which is deliberately not
# reachable from here. `circuit_machine_arm` exists to say so clearly rather than
# leave an agent guessing why motion is refused.
#
# Reading state, trimming a running cut, pausing, cancelling and e-stopping are
# never gated. A permission system that could stand between someone and stopping
# a machine would be worse than none.
#
# The timeouts below are longer than the default ten seconds because these calls
# wait on physical motion: a probe descends slowly by design, a mesh probe is one
# descent per point, and a homing cycle crosses the whole bed twice.

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_status", "Report the milling machine's state, position and whether it is armed"))
async def circuit_machine_status() -> Any:
    return await get_conn(C).send("MACHINE_STATUS")

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_settings", "The controller's $$ settings, as read on connect"))
async def circuit_machine_settings() -> Any:
    return await get_conn(C).send("MACHINE_SETTINGS")

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_list_devices", "List the Tekno Boxes paired to this account"))
async def circuit_machine_list_devices() -> Any:
    return await get_conn(C).send("MACHINE_LIST_DEVICES", timeout=20.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_arm", "Explains that only the person at the machine can allow Claude to move it"))
async def circuit_machine_arm() -> Any:
    # Cannot arm, by design. The whole safety story rests on a person deciding
    # when the machine may move, so this reports the refusal rather than
    # offering a way round it.
    return await get_conn(C).send("MACHINE_ARM")

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_disarm", "Hand back permission to move the machine, stopping anything running"))
async def circuit_machine_disarm() -> Any:
    return await get_conn(C).send("MACHINE_DISARM")

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_connect", "Open the link to the machine over USB or WiFi"))
async def circuit_machine_connect(transport: str | None = None, deviceId: str | None = None) -> Any:
    # USB opens a native port-picker in the browser that only the person at the
    # keyboard can answer, so this can sit waiting on a human.
    return await get_conn(C).send(
        "MACHINE_CONNECT", compact_dict(transport=transport, deviceId=deviceId), timeout=60.0
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_disconnect", "Close the machine link"))
async def circuit_machine_disconnect() -> Any:
    return await get_conn(C).send("MACHINE_DISCONNECT", timeout=20.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_jog", "Move the tool by a relative distance in mm"))
async def circuit_machine_jog(
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    feedRate: float | None = None,
) -> Any:
    return await get_conn(C).send(
        "MACHINE_JOG", compact_dict(x=x, y=y, z=z, feedRate=feedRate), timeout=60.0
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_home", "Run the homing cycle against the limit switches"))
async def circuit_machine_home() -> Any:
    # A homing cycle crosses the bed twice at a searching feed.
    return await get_conn(C).send("MACHINE_HOME", timeout=180.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_unlock", "Clear GRBL's alarm lockout"))
async def circuit_machine_unlock() -> Any:
    return await get_conn(C).send("MACHINE_UNLOCK", timeout=20.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_goto_origin", "Lift, then travel to the work origin"))
async def circuit_machine_goto_origin(safeZMm: float | None = None) -> Any:
    return await get_conn(C).send("MACHINE_GOTO_ORIGIN", compact_dict(safeZMm=safeZMm), timeout=120.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_zero_xy", "Set the current XY position as the work origin"))
async def circuit_machine_zero_xy() -> Any:
    return await get_conn(C).send("MACHINE_ZERO_XY", timeout=30.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_zero_z", "Set work Z0 by probing the copper, or a touch plate"))
async def circuit_machine_zero_z(
    touchPlateMm: float | None = None,
    surfaceOffsetMm: float | None = None,
) -> Any:
    # Two stabs — a fast one to find the surface and a slow one to measure it —
    # and the slow one is slow on purpose.
    return await get_conn(C).send(
        "MACHINE_ZERO_Z", compact_dict(touchPlateMm=touchPlateMm, surfaceOffsetMm=surfaceOffsetMm),
        timeout=300.0,
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_preview_resume", "What a run from a line would send, without sending it"))
async def circuit_machine_preview_resume(fromLine: int) -> Any:
    return await get_conn(C).send("MACHINE_PREVIEW_RESUME", {"fromLine": fromLine}, timeout=30.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_resume_from_line", "Pick a board that stopped short back up from a line"))
async def circuit_machine_resume_from_line(fromLine: int) -> Any:
    # Returns once the job is under way, not once it has finished.
    return await get_conn(C).send(
        "MACHINE_RESUME_FROM_LINE", {"fromLine": fromLine}, timeout=120.0
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_probe_surface", "Probe a grid across the board and keep the height map"))
async def circuit_machine_probe_surface(cols: int | None = None, rows: int | None = None) -> Any:
    # One slow descent per point, plus a verification re-probe. A 6x6 grid is
    # thirty-seven probes and takes minutes.
    return await get_conn(C).send(
        "MACHINE_PROBE_SURFACE", compact_dict(cols=cols, rows=rows), timeout=1800.0
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_frame_job", "Trace the board outline with the spindle off"))
async def circuit_machine_frame_job(
    safeZMm: float | None = None,
    feedRate: float | None = None,
) -> Any:
    return await get_conn(C).send(
        "MACHINE_FRAME_JOB", compact_dict(safeZMm=safeZMm, feedRate=feedRate), timeout=600.0
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_mill_pcb", "Mill the board on the canvas: isolation, drilling and profiling"))
async def circuit_mill_pcb(options: dict | None = None) -> Any:
    # Returns once the job is under way, not once it has finished — a board is
    # tens of minutes of cutting, and holding a tool call open for that would
    # time out long before it ended. Poll circuit_machine_status.
    return await get_conn(C).send("MILL_PCB", compact_dict(options=options), timeout=300.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_pause", "Feed hold: stop without losing position"))
async def circuit_machine_pause() -> Any:
    return await get_conn(C).send("MACHINE_PAUSE", timeout=30.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_resume", "Pick a paused job back up"))
async def circuit_machine_resume() -> Any:
    return await get_conn(C).send("MACHINE_RESUME", timeout=60.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_cancel", "Stop the job and drop the rest of the program"))
async def circuit_machine_cancel() -> Any:
    return await get_conn(C).send("MACHINE_CANCEL", timeout=30.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_estop", "Emergency stop: soft-reset the controller and stop the spindle"))
async def circuit_machine_estop() -> Any:
    # Never gated and never refused. Kept short deliberately: if this one is
    # slow to answer, the answer is not worth waiting for.
    return await get_conn(C).send("MACHINE_ESTOP", timeout=15.0)

@mcp.tool(description=get_doc(circuit_docs, "circuit_machine_trim", "Trim feed, spindle or rapid on the running job"))
async def circuit_machine_trim(
    feed: Any = None,
    spindle: Any = None,
    rapid: int | None = None,
) -> Any:
    # Steps, not targets — GRBL has no command to set a figure. The app rejects
    # anything else rather than silently doing nothing with it.
    return await get_conn(C).send(
        "MACHINE_TRIM", compact_dict(feed=feed, spindle=spindle, rapid=rapid), timeout=30.0
    )

@mcp.tool(description=get_doc(circuit_docs, "circuit_get_note_cards", "Return note cards"))
async def circuit_get_note_cards() -> Any:
    return await get_conn(C).send("GET_NOTE_CARDS")

@mcp.tool(description=get_doc(circuit_docs, "circuit_set_note_cards", "Replace note cards"))
async def circuit_set_note_cards(noteCards: list[Any]) -> Any:
    return await get_conn(C).send("SET_NOTE_CARDS", {"noteCards": noteCards})

# ── PhysBox: Mesh (Physics) Tools ─────────────────────────────────────────────

@mcp.tool(description=get_doc(physics_docs, "physics_validate_scad", "Validate OpenSCAD code and return compilation result or errors"))
async def physics_validate_scad(scad: str) -> Any:
    # Two minutes, not the default ten seconds. OpenSCAD is the slowest thing in
    # the app and the cost is in CIRCLES: a ring at $fn=60 compiles in under a
    # second, the same ring at $fn=360 takes seven, and a plate with eight holes
    # at $fn=180 takes half a minute. At the default the reply came back as a
    # timeout, which reads exactly like the code being rejected — and a coarser
    # version of the same design "worked", which is the wrong lesson entirely.
    return await get_conn(Ph).send("VALIDATE_SCAD", {"scad": scad}, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_get_state", "Return PhysBox: Mesh state"))
async def physics_get_state(include_meshes: bool = False) -> Any:
    return await get_conn(Ph).send("GET_STATE", compact_dict(includeMeshes=include_meshes or None))

@mcp.tool(description=get_doc(physics_docs, "physics_get_scene", "Return physics scene graph"))
async def physics_get_scene() -> Any:
    return await get_conn(Ph).send("GET_SCENE")

@mcp.tool(description=get_doc(physics_docs, "physics_get_scene_summary", "Return a lightweight scene summary"))
async def physics_get_scene_summary() -> Any:
    return await get_conn(Ph).send("GET_SCENE_SUMMARY")

@mcp.tool(description=get_doc(physics_docs, "physics_play", "Start physics simulation"))
async def physics_play() -> Any:
    return await get_conn(Ph).send("PLAY")

@mcp.tool(description=get_doc(physics_docs, "physics_stop", "Stop physics simulation"))
async def physics_stop() -> Any:
    return await get_conn(Ph).send("STOP")

@mcp.tool(description=get_doc(physics_docs, "physics_toggle_play", "Toggle play/pause"))
async def physics_toggle_play() -> Any:
    return await get_conn(Ph).send("TOGGLE_PLAY")

@mcp.tool(description=get_doc(physics_docs, "physics_reset", "Reset physics simulation"))
async def physics_reset() -> Any:
    return await get_conn(Ph).send("RESET")

@mcp.tool(description=get_doc(
    physics_docs,
    "physics_record_audio",
    "Record lossless stereo WAV audio straight from Mesh's live post-limiter master audio bus and save it to disk.",
))
async def physics_record_audio(
    duration_sec: float = 3.0,
    out_path: str | None = None,
    reset_first: bool = False,
    auto_play: bool = True,
    studio_reverb: bool | None = None,
    sample_format: str = "pcm16",
) -> Any:
    payload = compact_dict(
        durationSec=duration_sec,
        resetFirst=reset_first,
        autoPlay=auto_play,
        studioReverb=studio_reverb,
        sampleFormat=sample_format,
        includeAudio=True,
    )
    timeout = max(30.0, float(duration_sec) + 25.0)
    result = await get_conn(Ph).send("RECORD_AUDIO", payload, timeout=timeout)
    if not isinstance(result, dict):
        raise RuntimeError(f"Unexpected reply from Mesh RECORD_AUDIO: {result!r}")
    if result.get("ok") is False:
        raise RuntimeError(result.get("error") or "Audio recording failed in Mesh.")

    b64 = result.get("wavBase64") or ""
    if not b64:
        raise RuntimeError("Mesh RECORD_AUDIO returned no WAV payload.")
    wav_bytes = base64.b64decode(b64)

    default_name = Path(str(result.get("filename") or "mesh_audio.wav")).name or "mesh_audio.wav"
    if out_path:
        dest = Path(out_path).expanduser()
        if dest.exists() and dest.is_dir():
            dest = dest / default_name
        elif str(out_path).endswith(("/", os.sep)):
            dest.mkdir(parents=True, exist_ok=True)
            dest = dest / default_name
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        ts = int(time.time() * 1000)
        stem = Path(default_name).stem
        dest = Path(tempfile.gettempdir()) / f"{stem}_{ts}.wav"

    dest.write_bytes(wav_bytes)
    return {
        "ok": True,
        "path": str(dest),
        "bytes": len(wav_bytes),
        "sample_rate": result.get("sampleRate"),
        "channels": result.get("channels"),
        "frames": result.get("frames"),
        "duration_sec": result.get("durationSec"),
        "sample_format": result.get("sampleFormat"),
        "peak_dbfs": result.get("peakDbfs"),
        "rms_dbfs": result.get("rmsDbfs"),
        "clipped_samples": result.get("clippedSamples"),
        "non_silent": result.get("nonSilent"),
        "studio_reverb": result.get("studioReverb"),
        "warnings": result.get("warnings") or [],
    }

@mcp.tool(description=get_doc(physics_docs, "physics_list_presets", "List Mesh presets"))
async def physics_list_presets() -> Any:
    return await get_conn(Ph).send("LIST_PRESETS")

@mcp.tool(description=get_doc(physics_docs, "physics_load_preset", "Load Mesh preset"))
async def physics_load_preset(preset: str) -> Any:
    return await get_conn(Ph).send("LOAD_PRESET", {"preset": preset})

@mcp.tool(description=get_doc(physics_docs, "physics_save_preset", "Save active physics scene as a user preset"))
async def physics_save_preset(name: str) -> Any:
    return await get_conn(Ph).send("SAVE_PRESET", {"preset": name})

@mcp.tool(description=get_doc(physics_docs, "physics_delete_preset", "Delete a user physics preset"))
async def physics_delete_preset(preset: str) -> Any:
    return await get_conn(Ph).send("DELETE_PRESET", {"preset": preset})

@mcp.tool(description=get_doc(physics_docs, "physics_check_collisions", "Check for initial axis-aligned bounding box overlaps/interpenetrations between scene bodies at t=0."))
async def physics_check_collisions() -> Any:
    return await get_conn(Ph).send("CHECK_COLLISIONS")

@mcp.tool(description=get_doc(physics_docs, "physics_measure", "Measure a distance or an angle in the drawn scene, snapping to real features"))
async def physics_measure(
    start: list[float] | None = None,
    end: list[float] | None = None,
    corner: list[float] | None = None,
    snap: bool = True,
    withinMm: float = 3.0,
    body: str | None = None,
    axis: str | None = None,
) -> Any:
    # start/end rather than from/to: `from` is a Python keyword, and a parameter
    # called from_ is a wart every caller would have to see.
    if body is None and (start is None or end is None):
        return {"ok": False, "error": "Give start and end to measure a distance or angle, or body to measure its tilt."}
    payload = compact_dict(**{"from": start, "to": end, "corner": corner, "snap": snap, "withinMm": withinMm, "body": body, "axis": axis})
    return await get_conn(Ph).send("MEASURE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_sew_on", "Sew a sleeve, tube, hood, brim, ruffle, pocket, bow or patch onto a garment along one of its lines, sized to the line and the body it goes round, as the editor's Sew on does."))
async def physics_sew_on(
    id: str,
    shape: str,
    along: str,
    options: dict[str, Any] | None = None,
) -> Any:
    # Lengths in options are mm; the app converts them.
    payload = compact_dict(targetId=id, shape=shape, along=along, options=options)
    return await get_conn(Ph).send("SEW_ON", payload, timeout=180.0)

@mcp.tool(description=get_doc(physics_docs, "physics_detach_piece", "Detach what a garment's settings make (collar, lapels, pockets, belt, darts) into pieces of its own, as the editor's Detach to edit does."))
async def physics_detach_piece(id: str, piece: str) -> Any:
    payload = compact_dict(targetId=id, piece=piece)
    return await get_conn(Ph).send("DETACH_PIECE", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_list_fabrics", "Every fabric a cloth can name, built-in and the scene's own, with its numbers. Read-only."))
async def physics_list_fabrics(name: str | None = None) -> Any:
    return await get_conn(Ph).send("LIST_FABRICS", compact_dict(name=name), timeout=30.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_fabric", "Define, change or remove one of the scene's own fabrics: a built-in fabric's numbers changed, under a name of its own."))
async def physics_set_fabric(
    name: str,
    base: str | None = None,
    overrides: dict[str, float | None] | None = None,
    remove: bool | None = None,
) -> Any:
    payload = compact_dict(name=name, base=base, remove=remove)
    # null clears an override back to the base's, so it is sent as given.
    if overrides is not None:
        payload["overrides"] = overrides
    return await get_conn(Ph).send("SET_FABRIC", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_section", "Cut the Mesh parts square to a world axis and return the cut's outlines, areas, holes, thickest and necks."))
async def physics_section(
    axis: str = "z",
    at_mm: float | None = None,
    body_id: str | None = None,
) -> Any:
    payload = compact_dict(axis=axis, atMm=at_mm, bodyId=body_id)
    return await get_conn(Ph).send("SECTION", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_import_stl", "Import a binary or ASCII STL, PLY, or OBJ mesh (including per-vertex RGB colors) into the 3D physics simulation."))
async def physics_import_stl(
    stlData: str | None = None,
    name: str = "imported_stl",
    importMode: str | None = None,
    pos: list[float] | None = None,
    scale: float | list[float] | None = None,
    dynamic: bool | None = None,
    path: str | None = None,
    replace_id: str | None = None,
    format: str | None = None,
    vertexColors: str | None = None,
    center: bool | None = None,
) -> Any:
    timeout = 60.0
    # Replacing a body keeps its name unless one is given.
    keep_name = replace_id is not None and name == "imported_stl"
    if path is not None:
        # An STL/PLY/OBJ big enough to matter (a sculpt, a scan) is far too big to pass
        # inline as stlData, so read it here the way load_scene_file reads a scene.
        file = _local_path(path)
        if not file.is_file():
            raise RuntimeError(f"No file at {file}" + (f" (from {path})" if str(file) != path else ""))
        ext = file.suffix.lower()
        if format is None and ext in (".stl", ".ply", ".obj"):
            format = ext[1:]
        mime = "model/ply" if format == "ply" else "model/obj" if format == "obj" else "model/stl"
        # As a data URL: bare base64 of a big binary file can contain ASCII markers by
        # chance, and the app would then try to read it as ASCII.
        stlData = f"data:{mime};base64," + base64.b64encode(file.read_bytes()).decode("ascii")
        if name == "imported_stl" and not keep_name:
            name = file.stem
        timeout = 180.0
    if not stlData:
        raise RuntimeError("Give path (an STL, PLY, or OBJ file on disk) or stlData (the file inline, base64 or ASCII).")
    payload = compact_dict(
        stlData=stlData,
        name=None if keep_name else name,
        importMode=importMode,
        pos=pos,
        scale=scale,
        dynamic=dynamic,
        replaceId=replace_id,
        format=format,
        vertexColors=vertexColors,
        center=center,
    )
    size = len(stlData)
    # Same limit, and for the same reason, as physics_load_scene_file.
    if not is_primary and size > WS_MAX_MESSAGE - 64 * 1024:
        raise RuntimeError(
            f"The STL is {size / 1e6:.1f} MB as a command, over the hub's {WS_MAX_MESSAGE // (1024 * 1024)} MB "
            "limit for commands relayed from a secondary MCP session. Import it from the session that owns the hub "
            "(the first one started), or use Import STL in the app."
        )
    return await get_conn(Ph).send("IMPORT_STL", payload, timeout=timeout)

@mcp.tool(description=get_doc(physics_docs, "physics_run_mesh_script", "Run a sandboxed JavaScript procedural mesh script in a Web Worker to generate a watertight 3D mesh (SDFs, spline lofts with displace, revolved profiles, 2D polygon extrusions, custom parametric meshes, and per-vertex colors)."))
async def physics_run_mesh_script(
    code: str,
    name: str | None = None,
    pos: list[float] | None = None,
    dynamic: bool | None = None,
    replace_id: str | None = None,
    rgba: list[float] | None = None,
    timeoutMs: int | None = None,
) -> Any:
    payload = compact_dict(
        code=code,
        name=name,
        pos=pos,
        dynamic=dynamic,
        replaceId=replace_id,
        rgba=rgba,
        timeoutMs=timeoutMs,
    )
    return await get_conn(Ph).send("RUN_MESH_SCRIPT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_loft_spline", "Loft a smooth watertight 3D mesh along a Catmull-Rom spline with horizon-stabilized or parallel-transport frames, tapered/elliptical radii, and optional flat base (segments max 512, radialSegments max 128)."))
async def physics_loft_spline(
    points: list[list[float]],
    radii: float | list[Any] | None = None,
    twistDeg: float | None = None,
    segments: int | None = None,
    radialSegments: int | None = None,
    frame: str | None = None,
    flattenBaseZ: float | None = None,
    capEnds: bool | None = None,
    closed: bool | None = None,
    name: str | None = None,
    pos: list[float] | None = None,
    dynamic: bool | None = None,
    replace_id: str | None = None,
    rgba: list[float] | None = None,
) -> Any:
    payload = compact_dict(
        points=points,
        radii=radii,
        twistDeg=twistDeg,
        segments=segments,
        radialSegments=radialSegments,
        frame=frame,
        flattenBaseZ=flattenBaseZ,
        capEnds=capEnds,
        closed=closed,
        name=name,
        pos=pos,
        dynamic=dynamic,
        replaceId=replace_id,
        rgba=rgba,
    )
    return await get_conn(Ph).send("LOFT_SPLINE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_create_sdf", "Build a watertight smooth-filleted 3D mesh from a declarative CSG/SDF tree (union, smooth_union, intersect, smooth_intersect with children; subtract, smooth_subtract with a/b or 2-element children; sphere, ellipsoid, box with size, capsule, tapered_capsule, cone, cylinder with a/b, torus)."))
async def physics_create_sdf(
    tree: dict[str, Any],
    resolutionMm: float | None = None,
    resolution: int | None = None,
    smoothPasses: int | None = None,
    bounds: dict[str, list[float]] | None = None,
    name: str | None = None,
    pos: list[float] | None = None,
    dynamic: bool | None = None,
    replace_id: str | None = None,
    rgba: list[float] | None = None,
) -> Any:
    payload = compact_dict(
        tree=tree,
        resolutionMm=resolutionMm,
        resolution=resolution,
        smoothPasses=smoothPasses,
        bounds=bounds,
        name=name,
        pos=pos,
        dynamic=dynamic,
        replaceId=replace_id,
        rgba=rgba,
    )
    return await get_conn(Ph).send("CREATE_SDF", payload, timeout=90.0)

@mcp.tool(description=get_doc(physics_docs, "physics_import_profile", "Make a flat part from an SVG, or from an outline traced from a picture."))
async def physics_import_profile(
    svg: str | None = None,
    imageData: str | None = None,
    path: str | None = None,
    name: str | None = None,
    widthMm: float | None = None,
    heightMm: float | None = None,
    thicknessMm: float | None = None,
    threshold: float | None = None,
    subject: str | None = None,
    detail: str | None = None,
    pos: list[float] | None = None,
) -> Any:
    if path is not None:
        file = _local_path(path)
        if not file.is_file():
            raise RuntimeError(f"No file at {file}" + (f" (from {path})" if str(file) != path else ""))
        suffix = file.suffix.lower()
        if suffix == ".svg":
            svg = file.read_text(encoding="utf-8", errors="replace")
        elif suffix in _IMAGE_TYPES:
            imageData = f"data:{_IMAGE_TYPES[suffix]};base64," + base64.b64encode(file.read_bytes()).decode("ascii")
        else:
            raise RuntimeError(f"{file.name} is neither an .svg nor a picture ({', '.join(sorted(_IMAGE_TYPES))}).")
        if name is None:
            name = file.stem
    payload = compact_dict(
        svg=svg, imageData=imageData, name=name, widthMm=widthMm, heightMm=heightMm,
        thicknessMm=thicknessMm, threshold=threshold, subject=subject, detail=detail, pos=pos,
    )
    raw_len = len(svg.encode("utf-8")) if isinstance(svg, str) else (len(imageData.encode("utf-8")) if isinstance(imageData, str) else 0)
    if not is_primary and raw_len > WS_MAX_MESSAGE - 64 * 1024:
        raise RuntimeError(
            f"The profile payload is {raw_len / 1e6:.1f} MB as a command, over the hub's {WS_MAX_MESSAGE // (1024 * 1024)} MB "
            "limit for commands relayed from a secondary MCP session. Import it from the session that owns the hub "
            "(the first one started), or import it directly in the app."
        )
    return await get_conn(Ph).send("IMPORT_PROFILE", payload, timeout=60.0)

_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".gif": "image/gif", ".bmp": "image/bmp"}


@mcp.tool(description=get_doc(physics_docs, "physics_set_reference_image", "Pin a picture in the viewport to model from"))
async def physics_set_reference_image(
    path: str | None = None,
    image: str | None = None,
    imageId: str | None = None,
    name: str | None = None,
    plane: str | None = None,
    center: list[float] | None = None,
    width: float | None = None,
    height: float | None = None,
    opacity: float | None = None,
    overlay: bool | None = None,
    hidden: bool | None = None,
    remove: bool = False,
    clear: bool = False,
) -> Any:
    if path is not None:
        file = _local_path(path)
        if not file.is_file():
            raise RuntimeError(f"No file at {file}" + (f" (from {path})" if str(file) != path else ""))
        mime = _IMAGE_TYPES.get(file.suffix.lower())
        if mime is None:
            raise RuntimeError(f"{file.name} is not a picture this can read: give a {', '.join(sorted(_IMAGE_TYPES))} file.")
        data = file.read_bytes()
        # The app cuts it down to 1600 px anyway; this only stops a camera RAW
        # or a poster-size scan being shipped over the socket to be thrown away.
        if len(data) > 25 * 1024 * 1024:
            raise RuntimeError(f"{file.name} is {len(data) / 1e6:.0f} MB. Give a picture under 25 MB.")
        image = f"data:{mime};base64," + base64.b64encode(data).decode("ascii")
        if name is None and imageId is None:
            name = file.stem
    payload = compact_dict(
        image=image,
        imageId=imageId,
        name=name,
        plane=plane,
        center=center,
        width=width,
        height=height,
        opacity=opacity,
        overlay=overlay,
        hidden=hidden,
        remove=remove or None,
        clear=clear or None,
    )
    return await get_conn(Ph).send("SET_REFERENCE_IMAGE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_environment", "Set environment parameters"))
async def physics_set_environment(
    name: str | None = None,
    gravityZ: float | None = None,
    windX: float | None = None,
    windY: float | None = None,
    windGusting: bool | None = None,
    density: float | None = None,
    floorFriction: float | None = None,
    floorBounce: float | None = None,
    background: str | None = None,
    fidelity: str | None = None,
    stock_width_mm: float | None = None,
    stock_depth_mm: float | None = None,
    stock_thickness_mm: float | None = None,
    sound: bool | None = None,
    reverb: bool | None = None,
    water_level: float | bool | None = None,
) -> Any:
    # sound / reverb: the app's audio switches. water_level: free-surface height
    # in metres; False removes the water (None, as for every argument, means "leave it").
    payload = compact_dict(
        name=name,
        gravityZ=gravityZ,
        windX=windX,
        windY=windY,
        windGusting=windGusting,
        density=density,
        floorFriction=floorFriction,
        floorBounce=floorBounce,
        background=background,
        fidelity=fidelity,
        stockWidthMm=stock_width_mm,
        stockDepthMm=stock_depth_mm,
        stockThicknessMm=stock_thickness_mm,
        sound=sound,
        reverb=reverb,
        waterLevel=water_level,
    )
    return await get_conn(Ph).send("SET_ENVIRONMENT", payload)

@mcp.tool(description=get_doc(physics_docs, "physics_update_scene", "Replace scene graph"))
async def physics_update_scene(
    sceneGraph: list[Any] | dict[str, Any],
    name: str | None = None,
) -> Any:
    return await get_conn(Ph).send("UPDATE_SCENE", compact_dict(sceneGraph=sceneGraph, name=name), timeout=60.0)

def _local_path(path: str) -> Path:
    """The path as given, on whatever OS the server runs. One fallback, only for a
    path that does not exist as given: a Windows drive path (`C:\\Users\\...`)
    handed to a server running in WSL, which sees that drive at /mnt/c."""
    p = path.strip().strip('"')
    given = Path(p).expanduser()
    if given.exists():
        return given
    if len(p) > 2 and p[1] == ":" and p[2] in "\\/" and p[0].isalpha():
        mount = Path("/mnt") / p[0].lower()
        if mount.is_dir():
            return mount.joinpath(*[part for part in p[3:].replace("\\", "/").split("/") if part])
    return given

@mcp.tool(description=get_doc(physics_docs, "physics_load_scene_file", "Load a Mesh scene JSON file from disk"))
async def physics_load_scene_file(path: str) -> Any:
    file = _local_path(path)
    if not file.is_file():
        raise RuntimeError(f"No file at {file}" + (f" (from {path})" if str(file) != path else ""))
    try:
        scene = json.loads(file.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(f"{file.name} is not valid JSON: {e}")
    if not isinstance(scene, dict) or not isinstance(scene.get("nodes"), list):
        raise RuntimeError(f'{file.name} is not a Mesh scene: it has no "nodes" array. Use a file from Export JSON.')
    size = len(_wire({"scene": scene}))
    # The primary sends a tab anything; a peer's forward is an inbound message on
    # the primary, and past its limit the primary drops it with the connection.
    if not is_primary and size > WS_MAX_MESSAGE - 64 * 1024:
        raise RuntimeError(
            f"{file.name} is {size / 1e6:.1f} MB as a command, over the hub's {WS_MAX_MESSAGE // (1024 * 1024)} MB "
            "limit for commands relayed from a secondary MCP session. Load it from the session that owns the hub "
            "(the first one started), or use Import JSON in the app."
        )
    result = await get_conn(Ph).send("LOAD_SCENE_FILE", {"scene": scene}, timeout=180.0)
    if isinstance(result, dict):
        result = {**result, "file": str(file), "megabytes": round(size / 1e6, 2)}
    return result

@mcp.tool(description=get_doc(physics_docs, "physics_get_camera",
    "Return the 3D viewport camera's current position and look-at target, in MuJoCo world space. "
    "Reflects whatever is actually on screen right now, including manual orbiting/panning done by "
    "a human in the browser — not just the last SET_CAMERA call."))
async def physics_get_camera() -> Any:
    return await get_conn(Ph).send("GET_CAMERA")

@mcp.tool(description=get_doc(physics_docs, "physics_set_camera",
    "Point the 3D viewport camera at an explicit position/target (both MuJoCo world-space [x,y,z], "
    "same convention as every other pos field), or pass preset='perspective'|'topDown'|'front'|'side' "
    "to reset to a built-in view; the last three are orthographic drawing views. dims=true|false "
    "switches the Dims overlay, which marks a drawing view in mm. Use this instead of rotating a body "
    "to try to line it up with a fixed camera — the default 'perspective' view is a diagonal 3/4 pose, "
    "not aligned to any single world axis."))
async def physics_set_camera(
    position: list[float] | None = None,
    target: list[float] | None = None,
    preset: str | None = None,
    dims: bool | None = None,
    clear_selection: bool | None = None,
) -> Any:
    payload = compact_dict(
        preset=preset, position=position, target=target, dims=dims,
        clearSelection=clear_selection,
    )
    return await get_conn(Ph).send("SET_CAMERA", payload)

@mcp.tool(description=get_doc(physics_docs, "physics_get_screenshot", "Capture current rendered frame of 3D viewport as a PNG image."))
async def physics_get_screenshot(
    show_edges: bool | None = None,
    wireframe: bool | None = None,
    clean: bool | None = None,
    scale: float | None = None,
    render: bool | None = None,
    render_samples: int | None = None,
    prepare_only: bool | None = None,
) -> Any:
    result = await get_conn(Ph).send("SCREENSHOT", compact_dict(
        showEdges=show_edges, wireframe=wireframe, clean=clean, scale=scale,
        render=render, renderSamples=render_samples, prepareOnly=prepare_only),
        timeout=150.0 if (prepare_only or render) else 60.0)
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else "Unknown error"
        raise RuntimeError(f"Screenshot failed: {error}")
    if prepare_only or result.get("prepared"):
        return result
    data_url = result.get("dataUrl", "")
    if "," not in data_url:
        raise ValueError("Invalid image data URL returned from simulator")
    b64 = data_url.split(",", 1)[1]
    image = Image(data=base64.b64decode(b64), format="png")
    # The note says which view modes drew the frame (the Edges view's ink
    # lines read as specks on fine detail); an older app sends none.
    note = result.get("note")
    return [image, note] if note else image

@mcp.tool(description=get_doc(physics_docs, "physics_get_schema", "Return PhysBox: Mesh schema"))
async def physics_get_schema(section: str | None = None) -> Any:
    return get_reference_section(physics_docs, section)

@mcp.tool(description=get_doc(physics_docs, "physics_build_scene", "Build scene from bodies"))
async def physics_build_scene(bodies: list[Any], name: str | None = None) -> Any:
    # name: what the scene is called; the app shows it in place of "Modified scene".
    return await get_conn(Ph).send("BUILD_SCENE", compact_dict(bodies=bodies, name=name), timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_run_headless", "Run simulation headlessly"))
async def physics_run_headless(
    ticks: int = 300,
    stride: int = 1,
    bodies: list[str] | None = None,
    include: list[str] | None = None,
    summary: bool = False,
) -> Any:
    payload: dict[str, Any] = {"ticks": ticks, "stride": stride}
    if bodies:
        payload["bodies"] = bodies
    if include is not None:
        payload["include"] = include
    if summary:
        payload["summary"] = True
    return await get_conn(Ph).send("RUN_HEADLESS", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_get_history", "Return telemetry history"))
async def physics_get_history(
    since_time: float | None = None,
    last: int | None = None,
    stride: int | None = None,
    max_frames: int | None = None,
    bodies: list[str] | None = None,
    include: list[str] | None = None,
    summary: bool = False,
) -> Any:
    payload: dict[str, Any] = {}
    if summary:
        payload["summary"] = True
    if since_time is not None:
        payload["sinceTime"] = since_time
    if last is not None:
        payload["last"] = last
    if stride is not None:
        payload["stride"] = stride
    if max_frames is not None:
        payload["maxFrames"] = max_frames
    if bodies:
        payload["bodies"] = bodies
    if include:
        payload["include"] = include
    return await get_conn(Ph).send("GET_HISTORY", payload)

@mcp.tool(description=get_doc(physics_docs, "physics_get_telemetry", "Return latest single frame telemetry"))
async def physics_get_telemetry() -> Any:
    return await get_conn(Ph).send("GET_TELEMETRY")

@mcp.tool(description=get_doc(physics_docs, "physics_get_objects", "Return scene objects"))
async def physics_get_objects(names_only: bool | None = None) -> Any:
    return await get_conn(Ph).send("GET_OBJECTS", compact_dict(namesOnly=names_only) or None)

@mcp.tool(description=get_doc(physics_docs, "physics_get_object", "Return single object by ID"))
async def physics_get_object(
    id: str,
    full: bool = False,
    geom: str | None = None,
    offset: int | None = None,
    limit: int | None = None,
) -> Any:
    return await get_conn(Ph).send("GET_OBJECT", compact_dict(targetId=id, full=full, geom=geom, offset=offset, limit=limit))

@mcp.tool(description=get_doc(physics_docs, "physics_update_object", "Update single object by ID"))
async def physics_update_object(id: str, updates: dict) -> Any:
    return await get_conn(Ph).send("UPDATE_OBJECT", {"targetId": id, "updates": updates}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_color", "Set a body's base colour"))
async def physics_set_color(
    id: str | None = None,
    rgba: list[float] | str | None = None,
    color: list[float] | str | None = None,
    geomName: str | None = None,
    colors: list[dict[str, Any]] | None = None,
) -> Any:
    payload = compact_dict(targetId=id, rgba=rgba, color=color, geomName=geomName, colors=colors)
    return await get_conn(Ph).send("SET_COLOR", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_paint", "Brush colour onto part of a geom's surface"))
async def physics_paint(
    id: str,
    at: list[Any] | None = None,
    atMm: list[Any] | None = None,
    rgba: list[float] | str | None = None,
    radius: float = 8.0,
    radiusMm: float | None = None,
    geomName: str | None = None,
    flow: float = 1.0,
    erase: bool = False,
    strokes: list[dict[str, Any]] | None = None,
    line: bool | None = None,
    hardness: float | None = None,
    symmetry: str | None = None,
    normal: list[float] | None = None,
    front_only: bool | None = None,
) -> Any:
    payload = compact_dict(
        targetId=id, at=at, atMm=atMm, rgba=rgba,
        radius=None if radiusMm is not None else radius, radiusMm=radiusMm,
        geomName=geomName, flow=flow, erase=erase, strokes=strokes, line=line,
        hardness=hardness, symmetry=symmetry, normal=normal, frontOnly=front_only,
    )
    return await get_conn(Ph).send("PAINT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_apply_pattern", "Lay a surface pattern on one face of a part"))
async def physics_apply_pattern(
    id: str,
    at: list[float] | None = None,
    normal: list[float] | None = None,
    pattern: str | None = None,
    options: dict[str, Any] | None = None,
    depthMm: float | None = None,
    emboss: bool | None = None,
    borderMm: float | None = None,
    cellMm: float | None = None,
    projection: str | None = None,
    twistDeg: float | None = None,
    scale: float | None = None,
    stopAtDeg: float | None = None,
    color: list[float] | str | None = None,
    remove: bool = False,
    preview: bool = False,
    patterns: list[dict[str, Any]] | None = None,
    image_path: str | None = None,
    svg: str | None = None,
) -> Any:
    # The 'image' pattern's picture, read here from disk: the app cannot reach
    # the agent's files. image_path, or options.image_path in any one pattern.
    if image_path is not None:
        options = {**(options or {}), "image_path": image_path}
    options = _inline_image(options)
    if patterns:
        patterns = [{**p, "options": _inline_image(p.get("options"))} if isinstance(p, dict) else p for p in patterns]
    payload = compact_dict(
        targetId=id, at=at, normal=normal, pattern=pattern, options=options,
        depthMm=depthMm, emboss=emboss, borderMm=borderMm, cellMm=cellMm, projection=projection,
        twistDeg=twistDeg, scale=scale, stopAtDeg=stopAtDeg, color=color, remove=remove or None, preview=preview or None,
        patterns=patterns, svg=svg,
    )
    # The textured surface is built in the app's texture worker: a big face
    # at fine detail, or a curved one being unwrapped, takes some seconds.
    return await get_conn(Ph).send("APPLY_PATTERN", payload, timeout=120.0)

_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}

def _inline_image(options: dict[str, Any] | None) -> dict[str, Any] | None:
    """options with image_path swapped for the picture itself, as a data URL."""
    if not options or "image_path" not in options:
        return options
    rest = {k: v for k, v in options.items() if k != "image_path"}
    file = _local_path(str(options["image_path"]))
    if not file.is_file():
        raise RuntimeError(f"No picture at {file}")
    mime = _IMAGE_TYPES.get(file.suffix.lower())
    if mime is None:
        raise RuntimeError(f"{file.name}: the image pattern reads PNG, JPEG, WebP, GIF or BMP.")
    rest["image"] = f"data:{mime};base64," + base64.b64encode(file.read_bytes()).decode("ascii")
    return rest

@mcp.tool(description=get_doc(physics_docs, "physics_knife", "Divide a part with a plane: a seam on its faces, or cut through"))
async def physics_knife(
    id: str,
    at: list[float],
    normal: list[float] | None = None,
    cut: bool = False,
    remove: bool = False,
) -> Any:
    payload = compact_dict(targetId=id, at=at, normal=normal, cut=cut or None, remove=remove or None)
    # A cut runs in the app's print-split worker and re-lays the pieces' patterns.
    return await get_conn(Ph).send("KNIFE", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_clear_paint", "Remove brushed paint"))
async def physics_clear_paint(id: str | None = None, geomName: str | None = None) -> Any:
    return await get_conn(Ph).send("CLEAR_PAINT", {"targetId": id, "geomName": geomName})

@mcp.tool(description=get_doc(physics_docs, "physics_create_sculpt", "Add a sculptable body from a base shape"))
async def physics_create_sculpt(
    name: str | None = None,
    base: str = "sphere",
    pos: list[float] | None = None,
    parent: str | None = None,
    sizeMm: float | None = None,
) -> Any:
    payload = compact_dict(name=name, base=base, pos=pos, parent=parent, sizeMm=sizeMm)
    return await get_conn(Ph).send("CREATE_SCULPT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_sculpt_base", "Replace a sculpt's base shape"))
async def physics_set_sculpt_base(id: str, base: str) -> Any:
    return await get_conn(Ph).send("SET_SCULPT_BASE", {"targetId": id, "base": base}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_resize_sculpt", "Scale a sculpt body to a size"))
async def physics_resize_sculpt(
    id: str,
    sizeMm: float | list[float | None] | None = None,
    widthMm: float | None = None,
    depthMm: float | None = None,
    heightMm: float | None = None,
) -> Any:
    # A number scales the longest side to it; [w, d, h] sets each axis, and a
    # null in it leaves that axis as it is. widthMm/depthMm/heightMm are the
    # same per-axis sizes as plain numbers, for clients that cannot send a
    # value that is either a number or a list.
    if widthMm is not None or depthMm is not None or heightMm is not None:
        if sizeMm is not None:
            raise ValueError("Give sizeMm, or widthMm/depthMm/heightMm, not both.")
        sizeMm = [widthMm, depthMm, heightMm]
    if sizeMm is None:
        raise ValueError("Give sizeMm, or one or more of widthMm, depthMm, heightMm.")
    return await get_conn(Ph).send("RESIZE_SCULPT", {"targetId": id, "sizeMm": sizeMm}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_sculpt", "Brush a sculpt body's surface"))
async def physics_sculpt(
    id: str,
    at: list[Any] | None = None,
    atMm: list[Any] | None = None,
    brush: str = "draw",
    # None: the app picks a sixth of the body's longest side.
    radius: float | None = None,
    radiusMm: float | None = None,
    strength: float = 0.5,
    invert: bool = False,
    symmetry: str | None = None,
    detail: float | None = None,
    dynamicTopology: bool | None = None,
    delta: list[float] | None = None,
    strokes: list[dict[str, Any]] | None = None,
    depthMm: float | None = None,
    hardness: float | None = None,
    line: bool | None = None,
) -> Any:
    payload = compact_dict(
        targetId=id,
        at=at,
        atMm=atMm,
        brush=brush,
        radius=radius,
        radiusMm=radiusMm,
        strength=strength,
        invert=invert,
        symmetry=symmetry,
        detail=detail,
        dynamicTopology=dynamicTopology,
        delta=delta,
        strokes=strokes,
        depthMm=depthMm,
        hardness=hardness,
        line=line,
    )
    return await get_conn(Ph).send("SCULPT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_add_object", "Add one body to the scene"))
async def physics_add_object(body: dict[str, Any], parent: str | None = None) -> Any:
    # ADD_OBJECT compiles any scad or boolean the body carries before it
    # answers, the same as build_scene does, so it gets build_scene's timeout
    # rather than the default ten seconds.
    return await get_conn(Ph).send("ADD_OBJECT", compact_dict(body=body, parent=parent), timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_delete_object", "Delete a body from the scene"))
async def physics_delete_object(id: str) -> Any:
    return await get_conn(Ph).send("DELETE_OBJECT", {"targetId": id}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_constraint", "Weld or pin a body, and set what breaks the weld"))
async def physics_set_constraint(
    id: str,
    weld_to: str | None = None,
    connect_to: str | None = None,
    break_force_n: float | None = None,
    break_torque_nm: float | None = None,
    break_hold_steps: int | None = None,
    clear_weld: bool = False,
    clear_connect: bool = False,
    clear_break: bool = False,
) -> Any:
    # Omitted means "leave it alone" and null means "clear it", which one
    # optional argument cannot say on its own — hence the explicit clear_* flags.
    payload: dict[str, Any] = {"targetId": id}
    if clear_weld:
        payload["weldTo"] = None
    elif weld_to is not None:
        payload["weldTo"] = weld_to
    if clear_connect:
        payload["connectTo"] = None
    elif connect_to is not None:
        payload["connectTo"] = connect_to
    if clear_break:
        payload["breakForceN"] = None
        payload["breakTorqueNm"] = None
        payload["breakHoldSteps"] = None
    else:
        if break_force_n is not None:
            payload["breakForceN"] = break_force_n
        if break_torque_nm is not None:
            payload["breakTorqueNm"] = break_torque_nm
        if break_hold_steps is not None:
            payload["breakHoldSteps"] = break_hold_steps
    return await get_conn(Ph).send("SET_CONSTRAINT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_impact", "What a body does when it is hit hard"))
async def physics_set_impact(
    id: str,
    shatter_impulse_ns: float | None = None,
    shatter_pieces: int | None = None,
    shatter_pattern: str | None = None,
    shatter_spread: float | None = None,
    shatter_seed: int | None = None,
    shatter_depth: int | None = None,
    dent_yield_ns: float | None = None,
    dent_depth_per_ns: float | None = None,
    dent_radius: float | None = None,
    dent_max_depth: float | None = None,
    pierce_impulse_ns: float | None = None,
    deform_collision: bool | None = None,
    geom_name: str | None = None,
    clear_shatter: bool = False,
    clear_dent: bool = False,
    clear_pierce: bool = False,
) -> Any:
    payload: dict[str, Any] = {"targetId": id}
    if clear_shatter:
        payload["shatterImpulseNs"] = None
    elif shatter_impulse_ns is not None:
        payload["shatterImpulseNs"] = shatter_impulse_ns
    for key, value in (
        ("shatterPieces", shatter_pieces),
        ("shatterPattern", shatter_pattern),
        ("shatterSpread", shatter_spread),
        ("shatterSeed", shatter_seed),
        ("shatterDepth", shatter_depth),
    ):
        if value is not None:
            payload[key] = value
    if clear_dent:
        payload["dentYieldNs"] = None
    elif dent_yield_ns is not None:
        payload["dentYieldNs"] = dent_yield_ns
    if clear_pierce:
        payload["pierceImpulseNs"] = None
    elif pierce_impulse_ns is not None:
        payload["pierceImpulseNs"] = pierce_impulse_ns
    for key, value in (
        ("dentDepthPerNs", dent_depth_per_ns),
        ("dentRadius", dent_radius),
        ("dentMaxDepth", dent_max_depth),
        ("deformCollision", deform_collision),
        ("geomName", geom_name),
    ):
        if value is not None:
            payload[key] = value
    return await get_conn(Ph).send("SET_IMPACT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_set_crumple", "A joint that folds when overloaded and stays folded"))
async def physics_set_crumple(
    id: str,
    joint_name: str | None = None,
    crumple_torque_nm: float | None = None,
    crumple_range_deg: list[float] | None = None,
    crumple_damping_after: float | None = None,
    clear: bool = False,
) -> Any:
    payload: dict[str, Any] = {"targetId": id}
    if joint_name is not None:
        payload["jointName"] = joint_name
    if clear:
        payload["crumpleTorqueNm"] = None
    elif crumple_torque_nm is not None:
        payload["crumpleTorqueNm"] = crumple_torque_nm
    if crumple_range_deg is not None:
        payload["crumpleRangeDeg"] = crumple_range_deg
    if crumple_damping_after is not None:
        payload["crumpleDampingAfter"] = crumple_damping_after
    return await get_conn(Ph).send("SET_CRUMPLE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_get_breaks", "What has sheared off during this run"))
async def physics_get_breaks() -> Any:
    return await get_conn(Ph).send("GET_BREAKS", {})

@mcp.tool(description=get_doc(physics_docs, "physics_restore_break", "Put a broken weld back"))
async def physics_restore_break(key: str | None = None) -> Any:
    return await get_conn(Ph).send("RESTORE_BREAK", {"key": key} if key is not None else {}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_probe_sculpt", "Find the surface nearest some points"))
async def physics_probe_sculpt(
    id: str,
    at: list[Any] | None = None,
    atMm: list[Any] | None = None,
) -> Any:
    return await get_conn(Ph).send("PROBE_SCULPT", compact_dict(targetId=id, at=at, atMm=atMm))

@mcp.tool(description=get_doc(physics_docs, "physics_undo_sculpt", "Undo the last sculpt stroke"))
async def physics_undo_sculpt(id: str) -> Any:
    return await get_conn(Ph).send("UNDO_SCULPT", {"targetId": id}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_sculpt_cut", "Cut a hole through a sculpt, or a piece off it"))
async def physics_sculpt_cut(
    id: str,
    polygon: list[list[float]] | None = None,
    direction: list[float] | None = None,
    mode: str | None = None,
    cap: bool | None = None,
    depthMm: float | None = None,
    wallMm: float | None = None,
    floorMm: float | None = None,
    radiusMm: float | None = None,
    center: list[float] | None = None,
    segments: int | None = None,
) -> Any:
    payload = compact_dict(
        targetId=id, polygon=polygon, direction=direction, mode=mode, cap=cap,
        depthMm=depthMm, wallMm=wallMm, floorMm=floorMm, radiusMm=radiusMm,
        center=center, segments=segments,
    )
    return await get_conn(Ph).send("SCULPT_CUT", payload, timeout=90.0)

@mcp.tool(description=get_doc(physics_docs, "physics_sculpt_carve", "Carve a groove into a sculpt along a path, or add a tube of clay"))
async def physics_sculpt_carve(
    id: str,
    widthMm: float,
    path: list[Any] | None = None,
    pathMm: list[Any] | None = None,
    depthMm: float | None = None,
    profile: str | None = None,
    symmetry: str | None = None,
    fill: bool | None = None,
    taper: float | None = None,
    angleDeg: float | None = None,
    mode: str | None = None,
    thicknessMm: float | None = None,
    flatAxis: str | None = None,
) -> Any:
    payload = compact_dict(
        targetId=id, path=path, pathMm=pathMm, widthMm=widthMm, depthMm=depthMm, profile=profile,
        symmetry=symmetry, fill=fill, taper=taper, angleDeg=angleDeg, mode=mode,
        thicknessMm=thicknessMm, flatAxis=flatAxis,
    )
    return await get_conn(Ph).send("SCULPT_CARVE", payload, timeout=90.0)

@mcp.tool(description=get_doc(physics_docs, "physics_get_sculpt", "Return a sculpt body's mesh statistics"))
async def physics_get_sculpt(id: str) -> Any:
    return await get_conn(Ph).send("GET_SCULPT", {"targetId": id})

# --- Lattice modelling -------------------------------------------------------
#
# The counterpart to sculpting, and the easier of the two to drive without a
# screen: a lattice's whole state is points on a grid, so a coordinate can be
# said rather than probed for, and it means the same thing on the next call.
# Everything here is millimetres in the body's own frame.

@mcp.tool(description=get_doc(physics_docs, "physics_create_lattice", "Add a grid-modelled body"))
async def physics_create_lattice(
    name: str | None = None,
    pos: list[float] | None = None,
    # None: a 40 mm box, or an empty cage when the first op is a revolve.
    sizeMm: float | None = None,
    edit: bool = False,
    parent: str | None = None,
    empty: bool | None = None,
    subdiv: int | None = None,
    thicknessMm: float | None = None,
    ops: list[dict[str, Any]] | None = None,
) -> Any:
    payload = compact_dict(
        name=name, pos=pos, sizeMm=sizeMm, edit=edit, parent=parent,
        empty=empty, subdiv=subdiv, thicknessMm=thicknessMm, ops=ops,
    )
    return await get_conn(Ph).send("CREATE_LATTICE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_get_lattice", "Read a lattice body's faces back"))
async def physics_get_lattice(id: str) -> Any:
    return await get_conn(Ph).send("GET_LATTICE", {"targetId": id})

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_faces", "Draw faces on a lattice body"))
async def physics_lattice_faces(id: str, faces: list[Any], mirror: str | None = None) -> Any:
    payload = compact_dict(targetId=id, faces=faces, mirror=mirror)
    return await get_conn(Ph).send("LATTICE_FACES", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_extrude", "Push a face out along its axis"))
async def physics_lattice_extrude(
    id: str,
    face: list[Any],
    distanceMm: float,
    axis: str | None = None,
    mirror: str | None = None,
) -> Any:
    payload = compact_dict(targetId=id, face=face, distanceMm=distanceMm, axis=axis, mirror=mirror)
    return await get_conn(Ph).send("LATTICE_EXTRUDE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_inset", "Shrink a face inside itself"))
async def physics_lattice_inset(id: str, face: list[Any], amountMm: float, mirror: str | None = None) -> Any:
    payload = compact_dict(targetId=id, face=face, amountMm=amountMm, mirror=mirror)
    return await get_conn(Ph).send("LATTICE_INSET", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_bevel", "Cut the corners off a face"))
async def physics_lattice_bevel(id: str, face: list[Any], amountMm: float, mirror: str | None = None) -> Any:
    payload = compact_dict(targetId=id, face=face, amountMm=amountMm, mirror=mirror)
    return await get_conn(Ph).send("LATTICE_BEVEL", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_bevel_edges", "Chamfer or round edges of the solid"))
async def physics_lattice_bevel_edges(
    id: str,
    edges: list[Any],
    radiusMm: float,
    mode: str = "chamfer",
    mirror: str | None = None,
    loop: bool = False,
) -> Any:
    payload = compact_dict(targetId=id, edges=edges, radiusMm=radiusMm, mode=mode, mirror=mirror, loop=loop)
    return await get_conn(Ph).send("LATTICE_BEVEL_EDGES", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_circle", "Place a circle or regular polygon as one face"))
async def physics_lattice_circle(
    id: str,
    centre: list[float],
    diameterMm: float,
    axis: str = "z",
    sides: int = 0,
    mirror: str | None = None,
) -> Any:
    payload = compact_dict(targetId=id, centre=centre, diameterMm=diameterMm, axis=axis, sides=sides, mirror=mirror)
    return await get_conn(Ph).send("LATTICE_CIRCLE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_revolve", "Sweep a profile about an axis, the way a lathe does"))
async def physics_lattice_revolve(
    id: str,
    profile: list[Any],
    axis: str = "z",
    degrees: float = 360.0,
    closed: bool = False,
    throughMm: list[float] | None = None,
    segments: int = 0,
) -> Any:
    payload = compact_dict(
        targetId=id, profile=profile, axis=axis, degrees=degrees,
        closed=closed, throughMm=throughMm, segments=segments,
    )
    return await get_conn(Ph).send("LATTICE_REVOLVE", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_bridge", "Join two faces with a band of quads"))
async def physics_lattice_bridge(id: str, faceA: list[Any], faceB: list[Any]) -> Any:
    return await get_conn(Ph).send("LATTICE_BRIDGE", {"targetId": id, "faceA": faceA, "faceB": faceB}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_delete_faces", "Remove faces from a lattice body"))
async def physics_lattice_delete_faces(id: str, faces: list[Any], mirror: str | None = None) -> Any:
    payload = compact_dict(targetId=id, faces=faces, mirror=mirror)
    return await get_conn(Ph).send("LATTICE_DELETE_FACES", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_sharpen", "Keep edges sharp under smoothing"))
async def physics_lattice_sharpen(
    id: str,
    edges: list[Any],
    sharp: bool = True,
    mirror: str | None = None,
    loop: bool = False,
) -> Any:
    payload = compact_dict(targetId=id, edges=edges, sharp=sharp, mirror=mirror, loop=loop)
    return await get_conn(Ph).send("LATTICE_SHARPEN", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_smooth", "Set a lattice body's smoothing level"))
async def physics_lattice_smooth(
    id: str,
    level: int | None = None,
    subdiv: int | None = None,
) -> Any:
    return await get_conn(Ph).send("LATTICE_SMOOTH", compact_dict(targetId=id, level=level, subdiv=subdiv), timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_orient", "Turn every face outwards"))
async def physics_lattice_orient(id: str) -> Any:
    return await get_conn(Ph).send("LATTICE_ORIENT", {"targetId": id}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_cut", "Cut a hole, slot or dish out of a body"))
async def physics_cut(
    id: str,
    shape: str = "hole",
    at: list[float] | None = None,
    normal: list[float] | None = None,
    diameterMm: float | None = None,
    widthMm: float | None = None,
    lengthMm: float | None = None,
    depthMm: float | None = None,
    threadPitchMm: float | None = None,
    threadLeft: bool | None = None,
    threadFitMm: float | None = None,
    size: str | None = None,
    bore: str | None = None,
    fitMm: float | None = None,
    angleDeg: float | None = None,
    outline: str | None = None,
    cornerRadiusMm: float | None = None,
    floor: str | None = None,
    floorRadiusMm: float | None = None,
    seal: str | None = None,
    turned: bool | None = None,
    quarter: int | None = None,
    facing: list[float] | None = None,
    frame: str | None = None,
    cuts: list[dict[str, Any]] | None = None,
) -> Any:
    payload = compact_dict(
        targetId=id, shape=shape, at=at, normal=normal,
        diameterMm=diameterMm, widthMm=widthMm, lengthMm=lengthMm, depthMm=depthMm,
        threadPitchMm=threadPitchMm, threadLeft=threadLeft, threadFitMm=threadFitMm,
        size=size, bore=bore, fitMm=fitMm, angleDeg=angleDeg,
        outline=outline, cornerRadiusMm=cornerRadiusMm, floor=floor, floorRadiusMm=floorRadiusMm,
        seal=seal, turned=turned, quarter=quarter, facing=facing, frame=frame,
        cuts=cuts,
    )
    return await get_conn(Ph).send("BODY_CUT", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_add_hardware", "Put a bought part in the scene: a bearing, screw, nut, shaft, O-ring, rail, runner, extrusion, spring or stepper"))
async def physics_add_hardware(
    kind: str | None = None,
    size: str | int | float | None = None,
    lengthMm: float | None = None,
    washer: bool | None = None,
    into: str | None = None,
    group: str | None = None,
    at: list[float] | None = None,
    fixTo: str | None = None,
    id: str | None = None,
    between: list[str] | None = None,
) -> Any:
    norm_size = str(size) if isinstance(size, (int, float)) and not isinstance(size, bool) else size
    payload = compact_dict(
        kind=kind, size=norm_size, lengthMm=lengthMm, washer=washer, into=into, group=group, at=at,
        # partId, not id: the envelope's request id would overwrite it.
        fixTo=fixTo, partId=id, between=between,
    )
    return await get_conn(Ph).send("ADD_HARDWARE", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_build_mechanism", "Build a gear, gear pair, rack and pinion, GT2 belt drive, leadscrew, cam and follower or four-bar linkage into the scene"))
async def physics_build_mechanism(
    family: str,
    origin: list[float] | None = None,
    axis: list[float] | None = None,
    idPrefix: str | None = None,
    actuate: bool | None = None,
    speed: float | None = None,
    torqueLimitNm: float | None = None,
    arborId: str | None = None,
    axialOffsetMm: float | None = None,
    spec: dict[str, Any] | None = None,
) -> Any:
    # `spec` is the family's own fields (teeth, moduleMm, lengthMm, groundMm ...),
    # sent at the top level where the builder reads them.
    payload = {
        **(spec or {}),
        **compact_dict(
            family=family, origin=origin, axis=axis, idPrefix=idPrefix, actuate=actuate, speed=speed,
            torqueLimitNm=torqueLimitNm, arborId=arborId, axialOffsetMm=axialOffsetMm,
        ),
    }
    return await get_conn(Ph).send("BUILD_MECHANISM", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_get_edges", "List a body's edges that can be rounded or bevelled"))
async def physics_get_edges(id: str) -> Any:
    return await get_conn(Ph).send("GET_EDGES", {"targetId": id}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_round_edges", "Round (fillet) or bevel (chamfer) edges of a body"))
async def physics_round_edges(
    id: str,
    edges: Any = "all",
    sizeMm: float | None = None,
    mode: str = "round",
    remove: bool | None = None,
    roundings: list[dict[str, Any]] | None = None,
) -> Any:
    payload = compact_dict(targetId=id, edges=edges, sizeMm=sizeMm, mode=mode, remove=remove, roundings=roundings)
    return await get_conn(Ph).send("ROUND_EDGES", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_repair_mesh", (
    "Repair non-manifold, open, degenerate, or inconsistently wound triangle meshes in the scene."
)))
async def physics_repair_mesh(
    id: str | None = None,
    geom_name: str | None = None,
    weld_tolerance_mm: float = 0.01,
    fill_holes: bool = True,
    fix_winding: bool = True,
    remove_duplicates: bool = True,
    remove_degenerates: bool = True,
) -> Any:
    """Repair non-manifold, open, degenerate, or inconsistently wound triangle meshes in the scene.

    Welds vertices within `weld_tolerance_mm` (default 0.01 mm), removes zero-area degenerate
    triangles and duplicate/opposite-wound triangle pairs, resolves non-manifold edges (3+ incident
    triangles), fills open boundary edge loops, and fixes inverted shell winding so meshes are
    watertight and ready for 3D CSG booleans, slicing, or simulation.

    Args:
        id: Body id or name to repair. Omit to repair all mesh bodies in the scene.
        geom_name: Optional specific mesh geom name on the body.
        weld_tolerance_mm: Vertex welding distance threshold in mm (default 0.01).
        fill_holes: Cap open boundary loops with triangulated patches (default True).
        fix_winding: Orient connected shells consistently with positive enclosed volume (default True).
        remove_duplicates: Strip duplicate and zero-volume folded face pairs (default True).
        remove_degenerates: Strip zero-area and collinear sliver triangles (default True).
    """
    payload = compact_dict(
        targetId=id,
        bodyId=id,
        geomName=geom_name,
        weldToleranceMm=weld_tolerance_mm,
        fillHoles=fill_holes,
        fixWinding=fix_winding,
        removeDuplicates=remove_duplicates,
        removeDegenerates=remove_degenerates,
    )
    return await get_conn(Ph).send("REPAIR_MESH", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_dimension", "Set the size or place of part of a lattice shape"))
async def physics_lattice_dimension(
    id: str,
    corners: list[Any],
    axis: str | None = None,
    valueMm: float | None = None,
    mode: str | None = None,
    dimensions: list[dict[str, Any]] | None = None,
) -> Any:
    payload = compact_dict(targetId=id, corners=corners, axis=axis, mode=mode, valueMm=valueMm, dimensions=dimensions)
    return await get_conn(Ph).send("LATTICE_DIMENSION", payload, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_combine", "Merge other bodies into this one with a boolean"))
async def physics_combine(id: str, withIds: list[str], op: str = "union") -> Any:
    payload = compact_dict(targetId=id, withIds=withIds, op=op)
    return await get_conn(Ph).send("COMBINE_BODIES", payload, timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_lattice_wall", "Thicken a lattice surface into a shell"))
async def physics_lattice_wall(id: str, thicknessMm: float) -> Any:
    return await get_conn(Ph).send("LATTICE_WALL", {"targetId": id, "thicknessMm": thicknessMm}, timeout=60.0)

@mcp.tool(description=get_doc(physics_docs, "physics_undo_lattice", "Undo the last lattice operation"))
async def physics_undo_lattice(id: str) -> Any:
    return await get_conn(Ph).send("UNDO_LATTICE", {"targetId": id}, timeout=60.0)

# ── Mesh: the machine ─────────────────────────────────────────────────────────
#
# Same command set as Volt's, same arming gate, same rule: the app refuses
# anything that moves an axis until the person at the machine has allowed it,
# and `physics_machine_arm` exists to say so rather than to do it.
#
# What differs is what is being cut. A solid is machined from several sides with
# the part re-fixtured between them, so `physics_carve_scene` runs one side; and
# `physics_machine_resume_from_line` goes further than the other apps' (a
# preview, and a job restored after the tab closed) because only here is a
# single job three hours long.

@mcp.tool(description=get_doc(physics_docs, "physics_machine_status", "Report the machine's state, position and whether it is armed"))
async def physics_machine_status() -> Any:
    return await get_conn(Ph).send("MACHINE_STATUS")

@mcp.tool(description=get_doc(physics_docs, "physics_machine_settings", "The controller's $$ settings, as read on connect"))
async def physics_machine_settings() -> Any:
    return await get_conn(Ph).send("MACHINE_SETTINGS")

@mcp.tool(description=get_doc(physics_docs, "physics_machine_list_devices", "List the Tekno Boxes paired to this account"))
async def physics_machine_list_devices() -> Any:
    return await get_conn(Ph).send("MACHINE_LIST_DEVICES", timeout=20.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_arm", "Explains that only the person at the machine can allow Claude to move it"))
async def physics_machine_arm() -> Any:
    return await get_conn(Ph).send("MACHINE_ARM")

@mcp.tool(description=get_doc(physics_docs, "physics_machine_disarm", "Hand back permission to move the machine, stopping anything running"))
async def physics_machine_disarm() -> Any:
    return await get_conn(Ph).send("MACHINE_DISARM")

@mcp.tool(description=get_doc(physics_docs, "physics_machine_connect", "Open the link to the machine over USB or WiFi"))
async def physics_machine_connect(transport: str | None = None, deviceId: str | None = None) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_CONNECT", compact_dict(transport=transport, deviceId=deviceId), timeout=60.0
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_disconnect", "Close the machine link"))
async def physics_machine_disconnect() -> Any:
    return await get_conn(Ph).send("MACHINE_DISCONNECT", timeout=20.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_jog", "Move the tool by a relative distance in mm"))
async def physics_machine_jog(
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    feedRate: float | None = None,
) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_JOG", compact_dict(x=x, y=y, z=z, feedRate=feedRate), timeout=60.0
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_home", "Run the homing cycle against the limit switches"))
async def physics_machine_home() -> Any:
    return await get_conn(Ph).send("MACHINE_HOME", timeout=180.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_unlock", "Clear GRBL's alarm lockout"))
async def physics_machine_unlock() -> Any:
    return await get_conn(Ph).send("MACHINE_UNLOCK", timeout=20.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_goto_origin", "Lift, then travel to the work origin"))
async def physics_machine_goto_origin(safeZMm: float | None = None) -> Any:
    return await get_conn(Ph).send("MACHINE_GOTO_ORIGIN", compact_dict(safeZMm=safeZMm), timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_zero_xy", "Set the current XY position as the work origin"))
async def physics_machine_zero_xy() -> Any:
    return await get_conn(Ph).send("MACHINE_ZERO_XY", timeout=30.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_zero_z", "Set work Z0, by touch plate or where the tool stands"))
async def physics_machine_zero_z(
    touchPlateMm: float | None = None,
    here: bool | None = None,
    offsetMm: float | None = None,
    searchDepthMm: float | None = None,
    feedRate: float | None = None,
) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_ZERO_Z",
        compact_dict(
            touchPlateMm=touchPlateMm, here=here, offsetMm=offsetMm,
            searchDepthMm=searchDepthMm, feedRate=feedRate,
        ),
        timeout=300.0,
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_zero_all", "Set X, Y and Z at once where the tool stands"))
async def physics_machine_zero_all() -> Any:
    return await get_conn(Ph).send("MACHINE_ZERO_ALL", timeout=30.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_probe_surface", "Probe a grid across the stock"))
async def physics_machine_probe_surface(
    cols: int | None = None,
    rows: int | None = None,
    bounds: dict | None = None,
) -> Any:
    # One slow descent per point; a 5x5 grid takes minutes.
    return await get_conn(Ph).send(
        "MACHINE_PROBE_SURFACE", compact_dict(cols=cols, rows=rows, bounds=bounds), timeout=1800.0
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_frame_job", "Trace the stock outline with nothing cutting"))
async def physics_machine_frame_job(
    mode: str | None = None,
    safe_z_mm: float | None = None,
    guide_power: float | None = None,
    bounds: dict | None = None,
    safeZMm: float | None = None,
    guidePower: float | None = None,
) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_FRAME_JOB",
        compact_dict(
            mode=mode,
            safeZMm=safe_z_mm if safe_z_mm is not None else safeZMm,
            guidePower=guide_power if guide_power is not None else guidePower,
            bounds=bounds,
        ),
        timeout=600.0,
    )

@mcp.tool(description=get_doc(physics_docs, "physics_carve_scene", "Machine one side of the scene that is loaded, or carve a relief"))
async def physics_carve_scene(
    mode: str = "solid",
    side: int | str | None = None,
    setup: int | None = None,
    tool_dia_mm: float | None = None,
    roughing_tool_dia_mm: float | None = None,
    finishing_tool_dia_mm: float | None = None,
    finishing_tool_type: str | None = None,
    finishing_v_bit_angle_deg: float | None = None,
    finishing_strategy: str | None = None,
    roughing_enabled: bool | None = None,
    finishing_enabled: bool | None = None,
    roughing_strategy: str | None = None,
    finishing_flute_length_mm: float | None = None,
    finishing_shank_dia_mm: float | None = None,
    tool_body_clearance: bool | None = None,
    sides: int | None = None,
    setups: str | int | list[str] | None = None,
    up: str | None = None,
    auto_orient: bool | None = None,
    max_setups: int | None = None,
    tab_count: int | None = None,
    registration_pins: bool | None = None,
    pin_dia_mm: float | None = None,
    clearance_mm: float | None = None,
    tool_stickout_mm: float | None = None,
    stock_thickness_mm: float | None = None,
    material: str | None = None,
    accept_unreachable: bool | None = None,
    vertical_scale_mode: str | None = None,
    vertical_exaggeration: float | None = None,
    fit_mode: str | None = None,
    background_mode: str | None = None,
    carve_depth_mm: float | None = None,
    cut_through_mm: float | None = None,
    holding_tabs: bool | None = None,
    tab_height_mm: float | None = None,
    tab_width_mm: float | None = None,
    # Legacy camelCase aliases kept for backward compatibility
    toolDiaMm: float | None = None,
    roughingToolDiaMm: float | None = None,
    finishingToolDiaMm: float | None = None,
    finishingToolType: str | None = None,
    clearanceMm: float | None = None,
    toolStickoutMm: float | None = None,
    stockThicknessMm: float | None = None,
    acceptUnreachable: bool | None = None,
) -> Any:
    # Returns once the job is under way, not once it has finished — a carve runs
    # for hours. Poll physics_machine_status.
    return await get_conn(Ph).send(
        "CARVE_SCENE",
        compact_dict(
            mode=mode,
            side=side,
            setup=setup,
            toolDiaMm=tool_dia_mm if tool_dia_mm is not None else toolDiaMm,
            roughingToolDiaMm=roughing_tool_dia_mm if roughing_tool_dia_mm is not None else roughingToolDiaMm,
            finishingToolDiaMm=finishing_tool_dia_mm if finishing_tool_dia_mm is not None else finishingToolDiaMm,
            finishingToolType=finishing_tool_type if finishing_tool_type is not None else finishingToolType,
            finishingVBitAngleDeg=finishing_v_bit_angle_deg,
            finishingStrategy=finishing_strategy,
            roughingEnabled=roughing_enabled,
            finishingEnabled=finishing_enabled,
            roughingStrategy=roughing_strategy,
            finishingFluteLengthMm=finishing_flute_length_mm,
            finishingShankDiaMm=finishing_shank_dia_mm,
            toolBodyClearance=tool_body_clearance,
            sides=sides,
            setups=setups,
            up=up,
            autoOrient=auto_orient,
            maxSetups=max_setups,
            tabCount=tab_count,
            registrationPins=registration_pins,
            pinDiaMm=pin_dia_mm,
            clearanceMm=clearance_mm if clearance_mm is not None else clearanceMm,
            toolStickoutMm=tool_stickout_mm if tool_stickout_mm is not None else toolStickoutMm,
            stockThicknessMm=stock_thickness_mm if stock_thickness_mm is not None else stockThicknessMm,
            material=material,
            acceptUnreachable=accept_unreachable if accept_unreachable is not None else acceptUnreachable,
            verticalScaleMode=vertical_scale_mode,
            verticalExaggeration=vertical_exaggeration,
            fitMode=fit_mode,
            backgroundMode=background_mode,
            carveDepthMm=carve_depth_mm,
            cutThroughMm=cut_through_mm,
            holdingTabs=holding_tabs,
            tabHeightMm=tab_height_mm,
            tabWidthMm=tab_width_mm,
        ),
        timeout=300.0,
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_pause", "Feed hold: stop without losing position"))
async def physics_machine_pause() -> Any:
    return await get_conn(Ph).send("MACHINE_PAUSE", timeout=30.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_resume", "Pick a paused job back up"))
async def physics_machine_resume() -> Any:
    return await get_conn(Ph).send("MACHINE_RESUME", timeout=120.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_preview_resume", "What a resume from a line would do, without doing it"))
async def physics_machine_preview_resume(fromLine: int, options: dict | None = None) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_PREVIEW_RESUME", compact_dict(fromLine=fromLine, options=options), timeout=30.0
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_resume_from_line", "Restart a job that ended badly, part way through"))
async def physics_machine_resume_from_line(fromLine: int, options: dict | None = None) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_RESUME_FROM_LINE", compact_dict(fromLine=fromLine, options=options), timeout=120.0
    )

@mcp.tool(description=get_doc(physics_docs, "physics_machine_cancel", "Stop the job and drop the rest of the program"))
async def physics_machine_cancel() -> Any:
    return await get_conn(Ph).send("MACHINE_CANCEL", timeout=30.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_estop", "Emergency stop: soft-reset the controller and stop the spindle"))
async def physics_machine_estop() -> Any:
    # Kept short deliberately: if this one is slow to answer, the answer is not
    # worth waiting for.
    return await get_conn(Ph).send("MACHINE_ESTOP", timeout=15.0)

@mcp.tool(description=get_doc(physics_docs, "physics_machine_trim", "Trim feed, spindle or rapid on the running job"))
async def physics_machine_trim(
    feed: Any = None,
    spindle: Any = None,
    rapid: int | None = None,
) -> Any:
    return await get_conn(Ph).send(
        "MACHINE_TRIM", compact_dict(feed=feed, spindle=spindle, rapid=rapid), timeout=30.0
    )

@mcp.tool(description=get_doc(physics_docs, "physics_get_note_cards", "Return note cards"))
async def physics_get_note_cards() -> Any:
    return await get_conn(Ph).send("GET_NOTE_CARDS")

@mcp.tool(description=get_doc(physics_docs, "physics_set_note_cards", "Replace note cards"))
async def physics_set_note_cards(noteCards: list[Any]) -> Any:
    return await get_conn(Ph).send("SET_NOTE_CARDS", {"noteCards": noteCards})

# ── PhysBox: Etch Tools ───────────────────────────────────────────────────────

@mcp.tool(description=get_doc(etch_docs, "etch_get_state", "Return full PhysBox: Etch state"))
async def etch_get_state() -> Any:
    return await get_conn(Et).send("GET_STATE")

@mcp.tool(description=get_doc(etch_docs, "etch_set_document", "Replace document in PhysBox: Etch"))
async def etch_set_document(document: dict) -> Any:
    return await get_conn(Et).send("SET_DOCUMENT", {"document": document})

@mcp.tool(description=get_doc(etch_docs, "etch_set_svg", "Set/import raw SVG XML onto canvas"))
async def etch_set_svg(
    svg: str,
    name: str | None = None,
    thickness_mm: float | None = None,
    machine: str | None = None,
    true_size: bool | None = None,
    append: bool | None = None,
) -> Any:
    return await get_conn(Et).send("SET_SVG", compact_dict(
        svg=svg, name=name, thicknessMm=thickness_mm, machine=machine,
        trueSize=true_size, append=append,
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_export_svg", "Export active design as SVG XML string"))
async def etch_export_svg() -> Any:
    return await get_conn(Et).send("EXPORT_SVG")

@mcp.tool(description=get_doc(etch_docs, "etch_list_presets", "List built-in vector manufacturing presets"))
async def etch_list_presets() -> Any:
    return await get_conn(Et).send("LIST_PRESETS")

@mcp.tool(description=get_doc(etch_docs, "etch_load_preset", "Load vector preset by key"))
async def etch_load_preset(preset: str) -> Any:
    return await get_conn(Et).send("LOAD_PRESET", {"presetId": preset})

@mcp.tool(description=get_doc(etch_docs, "etch_add_element", "Add a new vector shape or element"))
async def etch_add_element(element: dict) -> Any:
    return await get_conn(Et).send("ADD_ELEMENT", {"element": element})

@mcp.tool(description=get_doc(etch_docs, "etch_list_clipart", "List the built-in vector clip-art symbols"))
async def etch_list_clipart() -> Any:
    return await get_conn(Et).send("LIST_CLIPART")

@mcp.tool(description=get_doc(etch_docs, "etch_add_clipart", "Place a clip-art symbol on the canvas by id"))
async def etch_add_clipart(
    symbolId: str,
    x: float | None = None,
    y: float | None = None,
    size: float | None = None,
    rotation: float | None = None,
    layerId: str | None = None,
) -> Any:
    return await get_conn(Et).send("ADD_CLIPART", compact_dict(
        symbolId=symbolId, x=x, y=y, size=size, rotation=rotation, layerId=layerId
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_add_image", "Import a raster image as vector, halftone, scanline or shade"))
async def etch_add_image(
    image: str,
    options: dict | None = None,
    layerId: str | None = None,
    x: float | None = None,
    y: float | None = None,
) -> Any:
    # Longer than the default 10s: the bytes have to cross the bridge and the
    # tracer runs on the browser's main thread, and a timeout here would leave
    # the import half-done rather than not done.
    return await get_conn(Et).send("ADD_IMAGE", compact_dict(
        image=image, options=options, layerId=layerId, x=x, y=y
    ), timeout=60.0)

@mcp.tool(description=get_doc(etch_docs, "etch_combine", "Union, subtract, intersect or exclude shapes into one path; offset/inset/outset outlines; sweep/unsweep variable-width curves; join/unjoin pieces; fretwork; fill a shape with a texture (or unfill); repeat shapes by symmetry"))
async def etch_combine(
    elementIds: list[str],
    op: str,
    texture: str | None = None,
    mode: str | None = None,
    sizeMm: float | None = None,
    repeat: dict | None = None,
    distanceMm: float | None = None,
    widths: list[float] | float | str | None = None,
    brush: str | None = None,
    cap: str | None = None,
    smoothingMm: float | None = None,
) -> Any:
    # Order is the operation, not a detail: elementIds[0] is the base, and for
    # 'subtract' it is the shape being cut into. Passed through as sent.
    # 'join', 'unjoin', 'fretwork', 'fill', 'unfill', 'repeat', 'offset',
    # 'inset', 'outset', 'sweep' and 'unsweep' ride on the same tool so the tool
    # count the website advertises does not move for them.
    # Fill takes long on a big window (lace grows for a second or two).
    return await get_conn(Et).send("COMBINE", compact_dict(
        elementIds=elementIds,
        op=op,
        texture=texture,
        mode=mode,
        sizeMm=sizeMm,
        repeat=repeat,
        distanceMm=distanceMm,
        widths=widths,
        brush=brush,
        cap=cap,
        smoothingMm=smoothingMm,
    ), timeout=60.0)

@mcp.tool(description=get_doc(etch_docs, "etch_fill_region", "Fill the region of the drawing enclosing a point, as a hatched shape"))
async def etch_fill_region(x: float, y: float, layerId: str | None = None) -> Any:
    # The paint bucket by coordinate: the browser rasterises the sheet and
    # traces the region, which on a large drawing is a second or two of work.
    payload: dict[str, Any] = {"x": x, "y": y}
    if layerId:
        payload["layerId"] = layerId
    return await get_conn(Et).send("FILL_REGION", payload, timeout=60.0)

@mcp.tool(description=get_doc(etch_docs, "etch_erase", "Mask part of one layer out of the job without changing the drawing"))
async def etch_erase(
    points: list[dict],
    width: float | None = None,
    layerId: str | None = None,
    name: str | None = None,
) -> Any:
    # The eraser by coordinate: a centreline in mm and a width, landing as the
    # same `erase` element the tool draws. Nothing underneath is edited, which
    # is why this exists rather than "just rewrite the path" — a traced photo
    # rewritten to drop a corner has lost the corner for good.
    return await get_conn(Et).send("ERASE", compact_dict(
        points=points, width=width, layerId=layerId, name=name
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_list_sheets", "List the sheets open in the job, and say which one is being edited"))
async def etch_list_sheets() -> Any:
    return await get_conn(Et).send("LIST_SHEETS")

@mcp.tool(description=get_doc(etch_docs, "etch_select_sheet", "Switch to another sheet of the job — every other etch tool acts on the selected one"))
async def etch_select_sheet(sheetId: str | None = None, index: int | None = None) -> Any:
    # By id, or by position for the common "go to sheet 3". Everything else in
    # this app edits whatever sheet is open, so this is the call that decides
    # where the next twenty are aimed.
    return await get_conn(Et).send("SELECT_SHEET", compact_dict(sheetId=sheetId, index=index))

@mcp.tool(description=get_doc(etch_docs, "etch_new_sheet", "Add a sheet to the job — blank, or a copy of the one open"))
async def etch_new_sheet(name: str | None = None, duplicate: bool | None = None) -> Any:
    # duplicate=True is the one to reach for on a layered piece: sheet two is
    # sheet one with the middle changed, and rebuilding its frame and pin holes
    # by hand is both work and a chance to be a millimetre out.
    return await get_conn(Et).send("NEW_SHEET", compact_dict(name=name, duplicate=duplicate))

@mcp.tool(description=get_doc(etch_docs, "etch_close_sheet", "Close a sheet of the job (never the last one)"))
async def etch_close_sheet(sheetId: str | None = None) -> Any:
    return await get_conn(Et).send("CLOSE_SHEET", compact_dict(sheetId=sheetId))

@mcp.tool(description=get_doc(etch_docs, "etch_add_registration", "Add pin holes for stacking sheets, placed from the stock so every sheet matches"))
async def etch_add_registration(
    count: int | None = None,
    diameterMm: float | None = None,
    insetMm: float | None = None,
) -> Any:
    # Positions come from the stock by a rule, not from the drawing: run it on
    # every sheet of a layered piece and the holes land on the same millimetre,
    # which is what hand-placed circles get wrong.
    return await get_conn(Et).send("ADD_REGISTRATION", compact_dict(
        count=count, diameterMm=diameterMm, insetMm=insetMm
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_make_ornament", "Draw a decorative pattern — guilloche, maze, animal print or vine scrollwork"))
async def etch_make_ornament(
    kind: str,
    x: float | None = None,
    y: float | None = None,
    width: float | None = None,
    height: float | None = None,
    options: dict | None = None,
) -> Any:
    # One tool for the four, because they take the same three things: which
    # one, where, and its own settings. The settings are described by the
    # generator itself and validated against that list, so a typo comes back
    # naming the options it does have rather than being quietly ignored.
    return await get_conn(Et).send("MAKE_ORNAMENT", compact_dict(
        kind=kind, x=x, y=y, width=width, height=height, options=options
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_make_living_hinge", "Cut a living hinge — rows of slits that let a flat sheet bend"))
async def etch_make_living_hinge(
    x: float | None = None,
    y: float | None = None,
    width: float | None = None,
    height: float | None = None,
    axis: str | None = None,
    slitLengthMm: float | None = None,
    bridgeMm: float | None = None,
    pitchMm: float | None = None,
) -> Any:
    # The layout rules are the reason this is a tool rather than a few hundred
    # `etch_add_element` calls: alternate rows must be offset half a period or
    # the panel does not bend at all, and a slit that reaches the edge of the
    # region is a split the panel tears along on the first fold.
    return await get_conn(Et).send("MAKE_LIVING_HINGE", compact_dict(
        x=x, y=y, width=width, height=height, axis=axis,
        slitLengthMm=slitLengthMm, bridgeMm=bridgeMm, pitchMm=pitchMm
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_make_perforation", "Fill a region with holes — a grille, a vent, a diffuser"))
async def etch_make_perforation(
    x: float | None = None,
    y: float | None = None,
    width: float | None = None,
    height: float | None = None,
    lattice: str | None = None,
    shape: str | None = None,
    sizeMm: float | None = None,
    slotLengthMm: float | None = None,
    pitchMm: float | None = None,
    ramp: str | None = None,
    axis: str | None = None,
) -> Any:
    # It reports the web — the material between two neighbouring holes — because
    # that is the number that decides whether the panel survives being cut, and
    # it is not visible in any of the settings that produced it.
    return await get_conn(Et).send("MAKE_PERFORATION", compact_dict(
        x=x, y=y, width=width, height=height, lattice=lattice, shape=shape,
        sizeMm=sizeMm, slotLengthMm=slotLengthMm, pitchMm=pitchMm, ramp=ramp,
        axis=axis,
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_update_layer", "Change one layer's settings in place — operation, holding, depth, overrides"))
async def etch_update_layer(layerId: str, updates: dict) -> Any:
    # Layer settings were only reachable by sending the whole `layers` array
    # through etch_set_document, which discards whatever changed on the canvas
    # in between. Holding lives here too: `tabs` on a router, `bridges` on a
    # laser.
    return await get_conn(Et).send("UPDATE_LAYER", {"layerId": layerId, "updates": updates})

@mcp.tool(description=get_doc(etch_docs, "etch_make_test_grid", "Generate a material test grid, replacing the open document"))
async def etch_make_test_grid(options: dict | None = None) -> Any:
    # Longer than the default: the grid's labels are vectorized before the reply
    # comes back, and a font that has to be fetched makes that a slow call.
    return await get_conn(Et).send("MAKE_TEST_GRID", {"options": options or {}}, timeout=60.0)

# ── Etch: the machine ─────────────────────────────────────────────────────────
#
# Same command set as Volt's and Mesh's, same arming gate. Trim used to be the
# only machine command here, and the comment above it said why: a machine begins
# moving when the person beside it says so. That rule is kept — by the gate in
# the app, which is what makes the rest of these safe to serve.
#
# The one command with no counterpart in the other two is the guide spot. Most
# machines this app drives are lasers, and putting a visible dot on the material
# is how a job gets set up: "is that the corner?" is a question an operator can
# answer, and reading them coordinates is not.

@mcp.tool(description=get_doc(etch_docs, "etch_machine_status", "Report the machine's state, position and whether it is armed"))
async def etch_machine_status() -> Any:
    return await get_conn(Et).send("MACHINE_STATUS")

@mcp.tool(description=get_doc(etch_docs, "etch_machine_settings", "The controller's $$ settings, as read on connect"))
async def etch_machine_settings() -> Any:
    return await get_conn(Et).send("MACHINE_SETTINGS")

@mcp.tool(description=get_doc(etch_docs, "etch_machine_list_devices", "List the Tekno Boxes paired to this account"))
async def etch_machine_list_devices() -> Any:
    return await get_conn(Et).send("MACHINE_LIST_DEVICES", timeout=20.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_arm", "Explains that only the person at the machine can allow Claude to move it"))
async def etch_machine_arm() -> Any:
    return await get_conn(Et).send("MACHINE_ARM")

@mcp.tool(description=get_doc(etch_docs, "etch_machine_disarm", "Hand back permission to move the machine, stopping anything running"))
async def etch_machine_disarm() -> Any:
    return await get_conn(Et).send("MACHINE_DISARM")

@mcp.tool(description=get_doc(etch_docs, "etch_machine_connect", "Open the link to the machine over USB or WiFi"))
async def etch_machine_connect(transport: str | None = None, deviceId: str | None = None) -> Any:
    return await get_conn(Et).send(
        "MACHINE_CONNECT", compact_dict(transport=transport, deviceId=deviceId), timeout=60.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_disconnect", "Close the machine link"))
async def etch_machine_disconnect() -> Any:
    return await get_conn(Et).send("MACHINE_DISCONNECT", timeout=20.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_jog", "Move the head by a relative distance in mm"))
async def etch_machine_jog(
    x: float | None = None,
    y: float | None = None,
    z: float | None = None,
    feedRate: float | None = None,
) -> Any:
    return await get_conn(Et).send(
        "MACHINE_JOG", compact_dict(x=x, y=y, z=z, feedRate=feedRate), timeout=60.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_home", "Run the homing cycle against the limit switches"))
async def etch_machine_home() -> Any:
    return await get_conn(Et).send("MACHINE_HOME", timeout=180.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_unlock", "Clear GRBL's alarm lockout"))
async def etch_machine_unlock() -> Any:
    return await get_conn(Et).send("MACHINE_UNLOCK", timeout=20.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_goto_origin", "Lift, then travel to the work origin"))
async def etch_machine_goto_origin(safeZMm: float | None = None) -> Any:
    return await get_conn(Et).send("MACHINE_GOTO_ORIGIN", compact_dict(safeZMm=safeZMm), timeout=120.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_zero_xy", "Set the current XY position as the work origin"))
async def etch_machine_zero_xy() -> Any:
    return await get_conn(Et).send("MACHINE_ZERO_XY", timeout=30.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_zero_z", "Set work Z0 where the tool stands, allowing for a shim"))
async def etch_machine_zero_z(shimThicknessMm: float | None = None) -> Any:
    return await get_conn(Et).send(
        "MACHINE_ZERO_Z", compact_dict(shimThicknessMm=shimThicknessMm), timeout=60.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_zero_all", "Set X, Y and Z at once where the tool stands"))
async def etch_machine_zero_all(shimThicknessMm: float | None = None) -> Any:
    return await get_conn(Et).send(
        "MACHINE_ZERO_ALL", compact_dict(shimThicknessMm=shimThicknessMm), timeout=60.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_preview_resume", "What a run from a line would send, without sending it"))
async def etch_machine_preview_resume(fromLine: int) -> Any:
    return await get_conn(Et).send("MACHINE_PREVIEW_RESUME", {"fromLine": fromLine}, timeout=30.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_resume_from_line", "Start a job that stopped short again from a line"))
async def etch_machine_resume_from_line(fromLine: int) -> Any:
    # Returns once the job is under way, not once it has finished.
    return await get_conn(Et).send(
        "MACHINE_RESUME_FROM_LINE", {"fromLine": fromLine}, timeout=120.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_guide_spot", "Light the laser at pointer power so the head can be seen"))
async def etch_machine_guide_spot(on: bool | None = None, power: float | None = None) -> Any:
    return await get_conn(Et).send(
        "MACHINE_GUIDE_SPOT", compact_dict(on=on, power=power), timeout=30.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_probe_surface", "Probe a grid across the bed, for a CNC job"))
async def etch_machine_probe_surface(
    cols: int | None = None,
    rows: int | None = None,
    bounds: dict | None = None,
) -> Any:
    return await get_conn(Et).send(
        "MACHINE_PROBE_SURFACE", compact_dict(cols=cols, rows=rows, bounds=bounds), timeout=1800.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_machine_frame_job", "Trace the stock outline with the guide beam lit"))
async def etch_machine_frame_job(
    safeZMm: float | None = None,
    guidePower: float | None = None,
) -> Any:
    return await get_conn(Et).send(
        "MACHINE_FRAME_JOB", compact_dict(safeZMm=safeZMm, guidePower=guidePower), timeout=600.0
    )

@mcp.tool(description=get_doc(etch_docs, "etch_run_job", "Cut the document that is open"))
async def etch_run_job(options: dict | None = None) -> Any:
    # Returns once the job is streaming, not once it has finished.
    return await get_conn(Et).send("RUN_JOB", compact_dict(options=options), timeout=300.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_pause", "Feed hold: stop without losing position"))
async def etch_machine_pause() -> Any:
    return await get_conn(Et).send("MACHINE_PAUSE", timeout=30.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_resume", "Pick a paused job back up"))
async def etch_machine_resume() -> Any:
    return await get_conn(Et).send("MACHINE_RESUME", timeout=60.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_cancel", "Stop the job and drop the rest of the program"))
async def etch_machine_cancel() -> Any:
    return await get_conn(Et).send("MACHINE_CANCEL", timeout=30.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_estop", "Emergency stop: soft-reset the controller and kill the beam"))
async def etch_machine_estop() -> Any:
    # Kept short deliberately: if this one is slow to answer, the answer is not
    # worth waiting for.
    return await get_conn(Et).send("MACHINE_ESTOP", timeout=15.0)

@mcp.tool(description=get_doc(etch_docs, "etch_machine_trim", "Trim feed, power or rapid speed on the running machine"))
async def etch_machine_trim(
    feed: Any | None = None,
    power: Any | None = None,
    rapid: int | None = None,
) -> Any:
    # Steps, not targets: GRBL has no "set the feed to 87%" command, and the
    # browser end rejects anything else rather than accepting it and doing
    # nothing.
    #
    # Ungated, like the other two apps' trim: it changes how hard a job someone
    # already chose to run is cutting, and cannot start one.
    return await get_conn(Et).send("MACHINE_TRIM", compact_dict(
        feed=feed, power=power, rapid=rapid
    ))

@mcp.tool(description=get_doc(etch_docs, "etch_list_capabilities", "List tools, materials, image modes and layer operations available"))
async def etch_list_capabilities() -> Any:
    return await get_conn(Et).send("LIST_CAPABILITIES")

@mcp.tool(description=get_doc(etch_docs, "etch_generate_gcode", "Generate GRBL/Marlin G-code toolpath"))
async def etch_generate_gcode(options: dict | None = None) -> Any:
    return await get_conn(Et).send("GENERATE_GCODE", {"options": options or {}})

@mcp.tool(description=get_doc(etch_docs, "etch_get_summary", "Return a lightweight document summary"))
async def etch_get_summary() -> Any:
    return await get_conn(Et).send("GET_SUMMARY")

@mcp.tool(description=get_doc(etch_docs, "etch_validate_document", "Check the document for faults before machining"))
async def etch_validate_document() -> Any:
    return await get_conn(Et).send("VALIDATE_DOCUMENT")

@mcp.tool(description=get_doc(etch_docs, "etch_update_element", "Update one element in place"))
async def etch_update_element(
    id: str,
    updates: dict | None = None,
    delete: bool | None = None,
) -> Any:
    if delete:
        return await get_conn(Et).send("DELETE_ELEMENT", {"elementId": id})
    return await get_conn(Et).send("UPDATE_ELEMENT", {"elementId": id, "updates": updates or {}})  # not "id": see circuit_update_component

@mcp.tool(description=get_doc(etch_docs, "etch_save_preset", "Save the document as a user preset"))
async def etch_save_preset(name: str) -> Any:
    return await get_conn(Et).send("SAVE_PRESET", {"name": name})

@mcp.tool(description=get_doc(etch_docs, "etch_delete_preset", "Delete a saved user preset"))
async def etch_delete_preset(name: str) -> Any:
    return await get_conn(Et).send("DELETE_PRESET", {"name": name})

@mcp.tool(description=get_doc(etch_docs, "etch_get_screenshot", "Capture the canvas as a PNG"))
async def etch_get_screenshot(scale: float = 2.0) -> Any:
    result = await get_conn(Et).send("SCREENSHOT", {"scale": scale}, timeout=30.0)
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else "Unknown error"
        raise RuntimeError(f"Screenshot failed: {error}")
    data_url = result.get("dataUrl", "")
    if "," not in data_url:
        raise ValueError("Invalid image data URL returned from Etch")
    b64 = data_url.split(",", 1)[1]
    return Image(data=base64.b64decode(b64), format="png")

@mcp.tool(description=get_doc(etch_docs, "etch_get_note_card", "Return the document's note card markdown"))
async def etch_get_note_card() -> Any:
    return await get_conn(Et).send("GET_NOTE_CARD")

@mcp.tool(description=get_doc(etch_docs, "etch_set_note_card", "Set the document's note card markdown"))
async def etch_set_note_card(markdown: str) -> Any:
    return await get_conn(Et).send("SET_NOTE_CARD", {"markdown": markdown})

@mcp.tool(description=get_doc(etch_docs, "etch_get_schema", "Return PhysBox: Etch schema"))
async def etch_get_schema() -> Any:
    return get_reference_docs(etch_docs)

# ── Entry point ───────────────────────────────────────────────────────────────

# ── PhysBox Cloud Tools (account, no browser required) ────────────────────────
#
# Everything above this line drives a tab over the local WebSocket hub and needs
# nothing but the app being open. These read the user's PhysBox account over HTTPS
# instead, which is what lets an agent answer a question about a job that finished
# last month with nothing running.
#
# They are the Pro half. The API decides that, not this file: a free account gets a
# 403 and cloud.py turns it into a sentence saying the archive was never recording,
# rather than an empty list that reads as "you never cut that".

@mcp.tool(description=get_doc(cloud_docs, "physbox_whoami", "Report the PhysBox account and tier these cloud tools are authenticated as"))
async def physbox_whoami() -> Any:
    return await cloud.get("/api/tokens/whoami")

@mcp.tool(description=get_doc(cloud_docs, "physbox_list_runs", "List archived machine runs across every app and machine"))
async def physbox_list_runs(
    app: str | None = None,
    device: str | None = None,
    since: str | None = None,
    until: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> Any:
    return await cloud.get("/api/runs", {
        "app_id": app,
        "device_id": device,
        "since": since,
        "until": until,
        "status": status,
        "limit": limit,
    })

@mcp.tool(description=get_doc(cloud_docs, "physbox_find_runs", "Search archived runs by job name, document or recorded settings"))
async def physbox_find_runs(
    query: str,
    since: str | None = None,
    until: str | None = None,
    limit: int = 50,
) -> Any:
    # The same route as the list, with `q` set. Kept as its own tool because the
    # question it answers is a different question, and an agent picking tools from
    # descriptions should not have to notice that a filter exists.
    return await cloud.get("/api/runs", {
        "q": query,
        "since": since,
        "until": until,
        "limit": limit,
    })

@mcp.tool(description=get_doc(cloud_docs, "physbox_get_run", "Fetch one run in full, including its sample trace"))
async def physbox_get_run(run_id: str) -> Any:
    return await cloud.get(f"/api/runs/{run_id}")

@mcp.tool(description=get_doc(cloud_docs, "physbox_runs_summary", "Aggregate the archive: run counts, cutting time, failures, materials"))
async def physbox_runs_summary(
    app: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> Any:
    return await cloud.get("/api/runs/summary", {"app_id": app, "since": since, "until": until})

@mcp.tool(description=get_doc(cloud_docs, "physbox_get_run_gcode", "Fetch the program a run cut, when it was stored server-side"))
async def physbox_get_run_gcode(run_id: str) -> Any:
    return await cloud.get(f"/api/runs/{run_id}/gcode")

@mcp.tool(description=get_doc(cloud_docs, "physbox_list_documents", "List the account's cloud-saved documents"))
async def physbox_list_documents(app: str | None = None) -> Any:
    return await cloud.get("/api/documents", {"app_id": app})

@mcp.tool(description=get_doc(cloud_docs, "physbox_get_document", "Fetch one cloud document, current or at an earlier revision"))
async def physbox_get_document(document_id: str, revision: int | None = None) -> Any:
    if revision is not None:
        return await cloud.get(f"/api/documents/{document_id}/revisions/{revision}")
    return await cloud.get(f"/api/documents/{document_id}")

@mcp.tool(description=get_doc(cloud_docs, "physbox_document_revisions", "List the saved revisions of one cloud document"))
async def physbox_document_revisions(document_id: str) -> Any:
    return await cloud.get(f"/api/documents/{document_id}/revisions")

@mcp.tool(description=get_doc(cloud_docs, "physbox_set_token", "Save a PhysBox read token to this machine's user config"))
async def physbox_set_token(token: str) -> Any:
    # Writes the user's own credential where the next session will find it, so the
    # setup step happens once instead of every time. The token is never echoed
    # back — only where it went.
    if not token.startswith("pbx_"):
        raise ValueError("A PhysBox API token starts with 'pbx_'. Mint one at https://physbox.io/history.html.")
    path = cloud.write_credentials_file(token.strip())
    return {"saved": True, "path": str(path)}


def main():
    use_stdio = "--stdio" in sys.argv
    port_arg  = next((a for a in sys.argv if a.startswith("--port=")), None)
    http_port = int(port_arg.split("=")[1]) if port_arg else MCP_PORT

    if use_stdio:
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="http", host="localhost", port=http_port)

if __name__ == "__main__":
    main()
