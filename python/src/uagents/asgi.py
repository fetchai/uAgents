import asyncio
import binascii
import contextlib
import ipaddress
import json
from datetime import datetime, timezone
from logging import Logger
from typing import Any
from uuid import UUID

import uvicorn
from pydantic import BaseModel, ValidationError
from pydantic.v1 import ValidationError as ValidationErrorV1
from pydantic.v1.error_wrappers import ErrorWrapper
from requests.structures import CaseInsensitiveDict
from uagents_core.envelope import Envelope
from uagents_core.identity import is_user_address
from uagents_core.models import ERROR_MESSAGE_DIGEST, ErrorMessage, Model

from uagents.communication import enclose_response_raw
from uagents.config import (
    DEFAULT_ENVELOPE_TIMEOUT_SECONDS,
    DEFAULT_MAX_BODY_SIZE_BYTES,
    RESPONSE_TIME_HINT_SECONDS,
)
from uagents.dispatch import dispatcher
from uagents.types import RestHandlerDetails, RestMethod
from uagents.utils import get_logger

HOST = "0.0.0.0"

# Proxy addresses whose X-Forwarded-For headers are trusted when deriving the
# client address. Passing this explicitly to uvicorn overrides its
# FORWARDED_ALLOW_IPS environment variable.
FORWARDED_ALLOW_IPS = "127.0.0.1,::1"

# Common network presets for REST endpoint access control. Loopback clients
# can always reach every endpoint, regardless of these presets.
ALL_NETWORKS = ["0.0.0.0/0", "::/0"]  # any client
DOCKER_NETWORKS = ["172.16.0.0/12"]  # default docker bridge networks

RESERVED_ENDPOINTS = ["/submit", "/messages", "/agent_info", "/connect", "/disconnect"]


def _is_local_client(client: tuple[str, int] | None) -> bool:
    """Check whether an ASGI client address is a local loopback address.

    Args:
        client (tuple[str, int] | None): The client address tuple from the ASGI
            scope, or None if the server did not provide one.

    Returns:
        bool: True if the client connected via a loopback address.
    """
    if client is None:
        return False
    try:
        return ipaddress.ip_address(client[0]).is_loopback
    except ValueError:
        return False


def _is_client_allowed(
    client: tuple[str, int] | None, allowed_networks: list[str] | None
) -> bool:
    """Check whether an ASGI client address may access a REST endpoint.

    Loopback clients are always allowed. Any other client is allowed only if
    its address falls within one of the endpoint's allowed networks.

    Args:
        client (tuple[str, int] | None): The client address tuple from the ASGI
            scope, or None if the server did not provide one.
        allowed_networks (list[str] | None): The networks (in CIDR notation or
            as single IP addresses) the endpoint is accessible from, on top of
            loopback. None means loopback only.

    Returns:
        bool: True if the client may access the endpoint.
    """
    if _is_local_client(client):
        return True
    if client is None or not allowed_networks:
        return False
    try:
        address = ipaddress.ip_address(client[0])
    except ValueError:
        return False
    for network in allowed_networks:
        try:
            if address in ipaddress.ip_network(network):
                return True
        except ValueError:
            # malformed networks are never matched: fail closed
            continue
    return False


class RequestBodyTooLargeError(Exception):
    """Raised when an incoming request body exceeds the maximum allowed size."""


async def _read_asgi_body(receive, max_size: int | None = None):
    """Read the entire body of an ASGI message, up to the given size limit.

    Args:
        receive: The ASGI receive callable.
        max_size (int | None): The maximum number of bytes to read; when
            exceeded, reading stops and RequestBodyTooLargeError is raised.
            If None, no limit is applied.

    Raises:
        RequestBodyTooLargeError: If the accumulated body exceeds max_size.
    """
    body = b""
    more_body = True

    while more_body:
        message = await receive()
        body += message.get("body", b"")
        if max_size is not None and len(body) > max_size:
            raise RequestBodyTooLargeError(f"request body exceeds {max_size} bytes")
        more_body = message.get("more_body", False)

    return body


class ASGIServer:
    """ASGI server for receiving incoming envelopes."""

    def __init__(
        self,
        port: int,
        loop: asyncio.AbstractEventLoop,
        queries: dict[tuple[str, UUID], asyncio.Future],
        logger: Logger | None = None,
        max_body_size: int | None = None,
        host: str = HOST,
        forwarded_allow_ips: str = FORWARDED_ALLOW_IPS,
    ):
        """
        Initialize the ASGI server.

        Args:
            port (int): The port to listen on.
            loop (asyncio.AbstractEventLoop): The event loop to use.
            queries (dict[tuple[str, UUID], asyncio.Future]): The dictionary of pending
                sync queries to resolve, keyed by (sender, session).
            logger (Logger | None): The logger to use.
            max_body_size (int | None): The maximum size of an incoming request body
                in bytes; larger requests are rejected with a 413 response. If None,
                DEFAULT_MAX_BODY_SIZE_BYTES is used.
            host (str): The host address to bind the server to. Defaults to all
                interfaces ("0.0.0.0"); use "127.0.0.1" to only accept local
                loopback connections.
            forwarded_allow_ips (str): Comma-separated list of proxy IP
                addresses whose X-Forwarded-For headers are trusted when deriving
                the client address. Defaults to the loopback addresses only
                ("127.0.0.1,::1"); this explicitly overrides uvicorn's
                FORWARDED_ALLOW_IPS environment variable. Set this only when
                the agent runs behind a trusted reverse proxy.
        """
        self._port = int(port)
        self._loop = loop
        self._queries = queries
        self._rest_handler_map: dict[
            tuple[str, RestMethod, str], RestHandlerDetails
        ] = {}
        self._logger = logger or get_logger("server")
        self._max_body_size = (
            max_body_size if max_body_size is not None else DEFAULT_MAX_BODY_SIZE_BYTES
        )
        self._host = host
        self._forwarded_allow_ips = forwarded_allow_ips
        self._server: uvicorn.Server | None = None

    @property
    def server(self) -> uvicorn.Server | None:
        """Property to access the underlying uvicorn server."""
        return self._server

    def add_rest_endpoint(
        self,
        address: str,
        method: RestMethod,
        endpoint: str,
        request: type[Model] | None,
        response: type[Model | BaseModel],
        allowed_networks: list[str] | None = None,
    ):
        """Add a REST endpoint to the server.

        Args:
            address (str): The address of the agent handling the endpoint.
            method (RestMethod): The HTTP method of the endpoint.
            endpoint (str): The path of the endpoint.
            request (type[Model] | None): The request model of the endpoint.
            response (type[Model | BaseModel]): The response model of the endpoint.
            allowed_networks (list[str] | None): Additional networks (in CIDR
                notation or as single IP addresses) whose clients may access the
                endpoint, on top of loopback clients, which are always allowed.
                Defaults to None, meaning only local clients can reach it.
        """
        self._rest_handler_map[(address, method, endpoint)] = RestHandlerDetails(
            method=method,
            endpoint=endpoint,
            request_model=request,
            response_model=response,
            allowed_networks=allowed_networks,
        )

    def has_rest_endpoint(self, method: RestMethod, endpoint: str) -> bool:
        """Check if the server has a REST endpoint registered."""
        if endpoint in RESERVED_ENDPOINTS:
            self._logger.warning(f"Endpoint {endpoint} is reserved")
            return True
        return any(
            meth == method and end == endpoint
            for sink, meth, end in self._rest_handler_map
        )

    def _get_rest_handler_details(
        self, method: RestMethod, endpoint: str
    ) -> dict[str, RestHandlerDetails]:
        handlers = {}
        for sink, meth, end in self._rest_handler_map:
            if meth == method and end == endpoint:
                handlers[sink] = self._rest_handler_map[(sink, meth, end)]
        return handlers

    async def _asgi_send(
        self,
        send,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | ErrorWrapper | None = None,
    ):
        header = (
            [[k.encode(), v.encode()] for k, v in headers.items()]
            if headers is not None
            else [[b"content-type", b"application/json"]]
        )

        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": header,
            }
        )

        if body is None:
            encoded_body = (
                b"{}" if [[b"content-type", b"application/json"]] in header else b""
            )
        else:
            encoded_body = json.dumps(body).encode()

        await send({"type": "http.response.body", "body": encoded_body})

    async def handle_readiness_probe(self, headers: CaseInsensitiveDict, send):
        """Handle a readiness probe sent via the HEAD method."""
        # Fail readiness probe immediately during shutdown
        if self._server and self._server.should_exit:
            await self._asgi_send(send=send, headers={"x-uagents-status": "not-ready"})
            return

        if b"x-uagents-address" not in headers:
            await self._asgi_send(
                send=send, headers={"x-uagents-status": "indeterminate"}
            )
        else:
            address = headers[b"x-uagents-address"].decode()  # type: ignore
            if not dispatcher.contains(address):
                await self._asgi_send(
                    send=send, headers={"x-uagents-status": "not-ready"}
                )
            else:
                await self._asgi_send(
                    send=send,
                    headers={
                        "x-uagents-status": "ready",
                        "x-uagents-response-time-hint": str(RESPONSE_TIME_HINT_SECONDS),
                    },
                )

    async def handle_missing_content_type(self, headers: CaseInsensitiveDict, send):
        """Handle missing content type header."""
        # if connecting from browser, return a 200 OK
        if b"user-agent" in headers:
            await self._asgi_send(send=send, body={"status": "OK - Agent is running"})
        else:  # otherwise, return a 400 Bad Request
            await self._asgi_send(
                send=send,
                status_code=400,
                body={"error": "missing header: content-type"},
            )

    async def serve(self):
        """Start the server."""
        config = uvicorn.Config(
            self,
            host=self._host,
            port=self._port,
            log_level="warning",
            forwarded_allow_ips=self._forwarded_allow_ips,
            headers=[
                ("Access-Control-Allow-Origin", "*"),
                ("Access-Control-Allow-Methods", "GET, POST, OPTIONS"),
                ("Access-Control-Allow-Headers", "*"),
                ("Access-Control-Allow-Credentials", "false"),
            ],
        )
        self._server = uvicorn.Server(config)
        self._logger.info(
            f"Starting server on http://{self._host}:{self._port} (Press CTRL+C to quit)"
        )

        with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
            await self._server.serve()

    async def _handle_rest(
        self,
        headers: CaseInsensitiveDict,
        handlers: dict[str, RestHandlerDetails],
        client: tuple[str, int] | None,
        send,
        receive,
    ):
        try:
            raw_contents = await _read_asgi_body(receive, self._max_body_size)
        except RequestBodyTooLargeError:
            self._logger.warning("Rejected request: body exceeds maximum size")
            await self._asgi_send(
                send=send,
                status_code=413,
                body={"error": "request body too large"},
            )
            return
        received_request: Model | None = None
        if len(handlers) > 1:
            if b"x-uagents-address" not in headers:
                await self._asgi_send(
                    send=send,
                    status_code=400,
                    body={
                        "error": "missing header: x-uagents-address",
                        "message": "Multiple handlers found for REST endpoint.",
                    },
                )
                return
            destination = headers[b"x-uagents-address"].decode()  # type: ignore
            rest_handler = handlers.get(destination)
        else:
            destination, rest_handler = handlers.popitem()

        if not rest_handler:
            await self._asgi_send(
                send=send, status_code=404, body={"error": "not found"}
            )
            return

        # endpoints are only accessible to loopback clients
        # unless access for additional networks was explicitly registered
        if not _is_client_allowed(client, rest_handler.allowed_networks):
            await self._asgi_send(
                send=send, status_code=403, body={"error": "forbidden"}
            )
            return

        if rest_handler.method == "POST" and rest_handler.request_model is not None:
            if not raw_contents:
                await self._asgi_send(
                    send=send, status_code=400, body={"error": "No request body found"}
                )
                return

            try:
                received_request = rest_handler.request_model.model_validate_json(
                    raw_contents
                )
            except ValidationErrorV1 as err:
                e = dict(err.errors().pop())
                self._logger.debug(f"Failed to validate REST request: {e}")
                await self._asgi_send(send=send, status_code=400, body=e)
                return

        # get & call the handler
        handler_response: (
            dict[str, Any] | Model | None
        ) = await dispatcher.dispatch_rest(
            destination=destination,
            method=rest_handler.method,
            endpoint=rest_handler.endpoint,
            message=received_request,
        )

        # ensure the response is parsed as valid
        try:
            if not isinstance(handler_response, dict) and not isinstance(
                handler_response, rest_handler.response_model
            ):
                raise ValueError(
                    {"error": "Handler response must be a dict or a model"}
                )
            validated_response = rest_handler.response_model.model_validate(
                handler_response
            )
        except (ValidationErrorV1, ValueError) as err:
            self._logger.debug(f"Failed to validate REST response: {err}")
            await self._asgi_send(
                send=send,
                status_code=500,
                body={"error": "Handler response does not match response schema."},
            )
            return

        # return the validated response
        await self._asgi_send(send=send, body=validated_response.model_dump())

    async def __call__(self, scope, receive, send):  #  pylint: disable=too-many-branches
        """
        Handle an incoming ASGI message, dispatching the envelope to the appropriate handler,
        and waiting for any queries to be resolved.
        """
        scope_type = scope["type"]
        if scope_type == "lifespan" or scope_type != "http":
            return  # lifespan events not implemented and only handle http

        headers = CaseInsensitiveDict(scope.get("headers", {}))
        request_method = scope["method"]
        request_path = scope["path"]

        # Handle OPTIONS preflight request for CORS
        if request_method == "OPTIONS":
            await self._asgi_send(send=send, status_code=204, headers={})
            return

        # check if the request is for a REST endpoint
        handlers: dict[str, RestHandlerDetails] = self._get_rest_handler_details(
            method=request_method, endpoint=request_path
        )
        if handlers:
            # access control is enforced per destination agent once the
            # handler has been resolved
            await self._handle_rest(
                headers, handlers, scope.get("client"), send, receive
            )
            return

        # check if the request is for agent communication and reject if not
        if request_path != "/submit":
            await self._asgi_send(
                send=send, status_code=404, body={"error": "not found"}
            )
            return

        if request_method == "HEAD":
            await self.handle_readiness_probe(headers, send)
            return

        if b"content-type" not in headers:
            await self.handle_missing_content_type(headers, send)
            return

        if b"application/json" not in headers[b"content-type"]:  # type: ignore
            await self._asgi_send(
                send=send, status_code=400, body={"error": "invalid content-type"}
            )
            return

        # read the entire payload, rejecting oversized bodies early
        try:
            raw_contents = await _read_asgi_body(receive, self._max_body_size)
        except RequestBodyTooLargeError:
            self._logger.warning("Rejected request: body exceeds maximum size")
            await self._asgi_send(
                send=send,
                status_code=413,
                body={"error": "request body too large"},
            )
            return

        try:
            contents = json.loads(raw_contents.decode())
        except (AttributeError, UnicodeDecodeError, json.JSONDecodeError):
            await self._asgi_send(
                send=send, status_code=400, body={"error": "empty or invalid payload"}
            )
            return

        try:
            env = Envelope.model_validate(contents)
        except ValidationError:
            await self._asgi_send(
                send=send,
                status_code=400,
                body={"error": "contents do not match envelope schema"},
            )
            return

        if not is_user_address(env.sender):  # verify signature if sent from agent
            try:
                env.verify()
            except Exception as err:
                self._logger.warning(f"Failed to verify envelope: {err}")
                await self._asgi_send(
                    send=send, status_code=400, body={"error": str(err)}
                )
                return

        if not dispatcher.contains(address=env.target):
            await self._asgi_send(
                send=send, status_code=400, body={"error": "unable to route envelope"}
            )
            return

        try:
            message = env.decode_payload()
        except (binascii.Error, UnicodeDecodeError) as err:
            self._logger.warning(f"Failed to decode envelope payload: {err}")
            await self._asgi_send(
                send=send,
                status_code=400,
                body={"error": "invalid payload encoding"},
            )
            return

        expects_response = headers.get(b"x-uagents-connection") == b"sync"  # type: ignore

        if expects_response:
            # Add a future that will be resolved once the query is answered
            self._queries[(env.sender, env.session)] = asyncio.Future()

        await dispatcher.dispatch_msg(
            sender=env.sender,
            destination=env.target,
            schema_digest=env.schema_digest,
            message=message,
            session=env.session,
        )

        # wait for any queries to be resolved
        if expects_response:
            timeout = (
                env.expires - datetime.now(timezone.utc).timestamp()
                if env.expires
                else DEFAULT_ENVELOPE_TIMEOUT_SECONDS
            )
            try:
                response_msg, schema_digest = await asyncio.wait_for(
                    self._queries[(env.sender, env.session)],
                    timeout,
                )
            except asyncio.TimeoutError:
                response_msg = ErrorMessage(
                    error="Query envelope expired"
                ).model_dump_json()
                schema_digest = ERROR_MESSAGE_DIGEST
            finally:
                # remove the pending query so stale entries don't accumulate
                self._queries.pop((env.sender, env.session), None)
            sender = env.target
            target = env.sender
            response = enclose_response_raw(
                json_message=response_msg,
                schema_digest=schema_digest,
                sender=sender,
                session=env.session,
                target=target,
            )
        else:
            response = "{}"

        await self._asgi_send(send=send, body=json.loads(response))
