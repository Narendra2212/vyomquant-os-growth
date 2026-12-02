"""A minimal obs-websocket 5.x client: handshake, authentication, request/response.

Written against the obs-websocket 5.x protocol document rather than against a third-party
wrapper, for two reasons. The agent needs seven requests and one event; a wrapper would be a
dependency, a version to track and a surface of features this agent must specifically *not*
expose. And the authentication string is three lines of hashing that are easier to read here
than to verify inside someone else's abstraction.

THE HANDSHAKE, AS THE PROTOCOL DEFINES IT.

    server -> Hello (op 0)        {rpcVersion, authentication?: {challenge, salt}}
    client -> Identify (op 1)     {rpcVersion, authentication?: <string>, eventSubscriptions}
    server -> Identified (op 2)   {negotiatedRpcVersion}

    client -> Request (op 6)      {requestType, requestId, requestData}
    server -> RequestResponse (7) {requestId, requestStatus: {result, code, comment}, responseData}
    server -> Event (op 5)        {eventType, eventData}

The authentication string is:

    secret  = base64(sha256(password + salt))
    auth    = base64(sha256(secret + challenge))

If `Hello` carries no `authentication` object the server has authentication disabled. This
client **refuses that case** unless the operator has explicitly opted in, which is the one place
it is deliberately stricter than the protocol: an unauthenticated obs-websocket on a developer's
machine is a mistake worth failing loudly on rather than silently working with.

WHY THE HOST IS CHECKED.

`connect()` refuses any host that is not a loopback address. obs-websocket is documented to bind
locally by default and the whole security argument for this design is that nothing reaches OBS
but a process on the same machine. A configuration file that pointed this client at a colleague's
IP would quietly dismantle that argument, so it is refused in code rather than in documentation.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import socket
from dataclasses import dataclass

log = logging.getLogger("obs_agent.obs")

#: The RPC version this client speaks. obs-websocket 5.x negotiates this in Identify.
RPC_VERSION = 1

#: Event subscriptions. `Outputs` (1 << 6 = 64) carries RecordStateChanged, which is how the
#: agent learns a recording stopped and where the file went without polling for it. Nothing else
#: is subscribed: an agent that received input or scene-item events would be receiving a
#: description of the operator's screen content it has no use for.
EVENT_SUB_OUTPUTS = 1 << 6


class ObsError(RuntimeError):
    """A failure talking to OBS. The message is shown to the operator and sent to Growth OS as
    a command error, so it names what happened and never the password."""


class ObsNotRunning(ObsError):
    """Nothing is listening on the OBS WebSocket port."""


class ObsAuthFailed(ObsError):
    """OBS rejected the password, or requires one that is not configured."""


@dataclass(frozen=True, slots=True)
class ObsInfo:
    obs_version: str
    websocket_version: str
    rpc_version: int


def _is_loopback(host: str) -> bool:
    """Whether a host name or address is unambiguously this machine.

    Resolved rather than string-matched, so `localhost` works and a name that merely looks
    local does not. Every resolved address must be loopback: a name with one loopback and one
    routable address is refused, because the client would then be one DNS change away from
    talking to another machine.
    """
    try:
        resolved = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not resolved:
        return False
    for entry in resolved:
        try:
            if not ipaddress.ip_address(entry[4][0]).is_loopback:
                return False
        except ValueError:
            return False
    return True


class ObsClient:
    """One connection to a local OBS. Not thread-safe; the agent drives it from one task."""

    def __init__(self, host: str = "127.0.0.1", port: int = 4455, password: str = "",
                 *, allow_unauthenticated: bool = False, timeout: float = 10.0) -> None:
        if not _is_loopback(host):
            raise ObsError(
                f"This agent only connects to OBS on this machine, and {host!r} is not a "
                f"loopback address. obs-websocket must stay bound to 127.0.0.1; exposing it to "
                f"a network would turn a local recorder into a remotely operable one.")
        self.host = host
        self.port = int(port)
        self._password = password
        self._allow_unauthenticated = allow_unauthenticated
        self._timeout = timeout
        self._ws = None
        self._request_id = 0
        self.info: ObsInfo | None = None
        #: Set by the RecordStateChanged event, read by the agent. The output path arrives on
        #: the event that reports the stop, which is the only place obs-websocket gives it
        #: without a second request.
        self.last_record_stop: dict | None = None

    # -- lifecycle ----------------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._ws is not None

    async def connect(self) -> ObsInfo:
        """Open the socket, complete the handshake, and read the version.

        Raises `ObsNotRunning` when nothing is listening, which the agent reports as "OBS is not
        running" rather than as a failure -- it is the normal state of a workstation most of the
        time.
        """
        import websockets

        url = f"ws://{self.host}:{self.port}"
        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(url, max_size=16 * 1024 * 1024,
                                   open_timeout=self._timeout),
                timeout=self._timeout + 2)
        except (OSError, asyncio.TimeoutError) as exc:
            self._ws = None
            raise ObsNotRunning(
                f"Nothing is listening on {self.host}:{self.port}. Start OBS and enable "
                f"Tools -> WebSocket Server Settings.") from None
        except Exception as exc:  # noqa: BLE001 - websockets raises its own hierarchy
            self._ws = None
            raise ObsNotRunning(
                f"Could not open the OBS WebSocket ({type(exc).__name__}).") from None

        try:
            hello = await self._recv_op(0)
            await self._identify(hello)
            await self._recv_op(2)
        except ObsError:
            await self.close()
            raise
        except Exception as exc:  # noqa: BLE001
            await self.close()
            raise ObsError(f"The OBS handshake failed ({type(exc).__name__}).") from None

        version = await self.request("GetVersion")
        self.info = ObsInfo(
            obs_version=str(version.get("obsVersion") or ""),
            websocket_version=str(version.get("obsWebSocketVersion") or ""),
            rpc_version=int(version.get("rpcVersion") or RPC_VERSION))
        log.info("connected to OBS %s (obs-websocket %s)",
                 self.info.obs_version, self.info.websocket_version)
        return self.info

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001 - closing a dead socket is not an error
                pass
        self._ws = None
        self.info = None

    # -- handshake ----------------------------------------------------------------------------

    @staticmethod
    def authentication_string(password: str, salt: str, challenge: str) -> str:
        """The obs-websocket 5.x authentication string.

        A static method so it can be tested directly against the worked example in the protocol
        document, which is the only way to be sure the two hashing rounds are in the right
        order.
        """
        secret = base64.b64encode(
            hashlib.sha256((password + salt).encode()).digest()).decode()
        return base64.b64encode(
            hashlib.sha256((secret + challenge).encode()).digest()).decode()

    async def _identify(self, hello: dict) -> None:
        data = hello.get("d") or {}
        auth = data.get("authentication")
        payload: dict = {"rpcVersion": RPC_VERSION,
                         "eventSubscriptions": EVENT_SUB_OUTPUTS}
        if auth:
            if not self._password:
                raise ObsAuthFailed(
                    "OBS requires a WebSocket password and none is configured. Run "
                    "`python -m obs_agent set-password` to store it in Windows Credential "
                    "Manager.")
            payload["authentication"] = self.authentication_string(
                self._password, str(auth.get("salt") or ""), str(auth.get("challenge") or ""))
        elif not self._allow_unauthenticated:
            # Stricter than the protocol, deliberately. See the module docstring.
            raise ObsAuthFailed(
                "This OBS has WebSocket authentication disabled. Enable it in Tools -> "
                "WebSocket Server Settings and set a password. An unauthenticated "
                "obs-websocket can be driven by any process on this machine.")
        await self._send({"op": 1, "d": payload})

    # -- transport ----------------------------------------------------------------------------

    async def _send(self, message: dict) -> None:
        if self._ws is None:
            raise ObsError("Not connected to OBS.")
        await self._ws.send(json.dumps(message))

    async def _recv(self) -> dict:
        if self._ws is None:
            raise ObsError("Not connected to OBS.")
        raw = await asyncio.wait_for(self._ws.recv(), timeout=self._timeout)
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            raise ObsError("OBS sent a message that is not JSON.") from None
        if not isinstance(parsed, dict):
            raise ObsError("OBS sent a message that is not an object.")
        return parsed

    async def _recv_op(self, op: int) -> dict:
        """Read until the expected opcode, folding events in as they arrive.

        Events and responses share one socket, so anything that reads a response has to be
        willing to see an event first. Recording them rather than discarding them is what lets
        `last_record_stop` be populated by whichever read happened to see it.
        """
        for _ in range(20):
            message = await self._recv()
            if message.get("op") == 5:
                self._on_event(message.get("d") or {})
                continue
            if message.get("op") == op:
                return message
            if message.get("op") == 7:
                # A response to a request we are no longer waiting for. Dropped: request ids
                # make a stale response identifiable, and acting on one would be worse.
                continue
        raise ObsError(f"OBS did not send the expected message (op {op}).")

    def _on_event(self, data: dict) -> None:
        if data.get("eventType") != "RecordStateChanged":
            return
        payload = data.get("eventData") or {}
        state = str(payload.get("outputState") or "")
        log.debug("record state: %s", state)
        if state == "OBS_WEBSOCKET_OUTPUT_STOPPED":
            # `outputPath` only appears on the stop event, which is why the agent listens at all
            # rather than polling GetRecordStatus and asking separately where the file went.
            self.last_record_stop = {"output_path": str(payload.get("outputPath") or "")}

    async def drain_events(self, seconds: float = 0.2) -> None:
        """Read any pending events without waiting for a response.

        Called on each agent poll so `last_record_stop` is current. Bounded and silent on
        timeout: no pending event is the normal case.
        """
        if self._ws is None:
            return
        deadline = asyncio.get_event_loop().time() + seconds
        while asyncio.get_event_loop().time() < deadline:
            try:
                message = await asyncio.wait_for(self._ws.recv(), timeout=0.05)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                return
            try:
                parsed = json.loads(message)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict) and parsed.get("op") == 5:
                self._on_event(parsed.get("d") or {})

    async def request(self, request_type: str, data: dict | None = None) -> dict:
        """Issue one obs-websocket request and return its responseData.

        Raises `ObsError` with the server's own comment when `requestStatus.result` is false,
        because OBS's message ("output not active", "scene not found") is more useful to an
        operator than anything this client could synthesise.
        """
        self._request_id += 1
        request_id = str(self._request_id)
        await self._send({"op": 6, "d": {"requestType": request_type,
                                         "requestId": request_id,
                                         "requestData": data or {}}})
        for _ in range(20):
            message = await self._recv()
            if message.get("op") == 5:
                self._on_event(message.get("d") or {})
                continue
            if message.get("op") != 7:
                continue
            payload = message.get("d") or {}
            if payload.get("requestId") != request_id:
                continue
            status = payload.get("requestStatus") or {}
            if not status.get("result"):
                raise ObsError(
                    f"OBS refused {request_type}: "
                    f"{status.get('comment') or status.get('code') or 'no reason given'}")
            return payload.get("responseData") or {}
        raise ObsError(f"OBS did not answer {request_type}.")
