# pylint: disable=protected-access
import asyncio
import unittest
from collections.abc import Callable

from uagents import Agent, Context, Model
from uagents.agent import _default_event_loop
from uagents.resolver import GlobalResolver
from uagents.types import RestHandlerDetails


class Message(Model):
    message: str


class Query(Model):
    query: str


class Response(Model):
    response: str


MESSAGE_DIGEST = Model.build_schema_digest(Message)
QUERY_DIGEST = Model.build_schema_digest(Query)


alice = Agent(
    name="alice", seed="alice recovery password", enable_agent_inspector=False
)


class TestDefaultEventLoop(unittest.TestCase):
    def setUp(self) -> None:
        try:
            self._previous_loop = asyncio.get_event_loop()
        except RuntimeError:
            self._previous_loop = None
        self._test_loop: asyncio.AbstractEventLoop | None = None

    def tearDown(self) -> None:
        if self._test_loop is not None and not self._test_loop.is_closed():
            self._test_loop.close()
        if self._previous_loop is not None and not self._previous_loop.is_closed():
            asyncio.set_event_loop(self._previous_loop)
        else:
            asyncio.set_event_loop(None)

    def test_returns_explicit_loop(self) -> None:
        explicit = asyncio.new_event_loop()
        self.assertIs(_default_event_loop(explicit), explicit)
        explicit.close()

    def test_creates_loop_when_thread_has_none(self) -> None:
        asyncio.set_event_loop(None)
        result = _default_event_loop(None)
        self._test_loop = result
        self.assertFalse(result.is_closed())
        self.assertIs(asyncio.get_event_loop(), result)

    def test_replaces_closed_thread_loop(self) -> None:
        closed = asyncio.new_event_loop()
        closed.close()
        asyncio.set_event_loop(closed)
        result = _default_event_loop(None)
        self._test_loop = result
        self.assertFalse(result.is_closed())
        self.assertIsNot(result, closed)


class TestAgent(unittest.TestCase):
    def setUp(self) -> None:
        self.agent = alice
        return super().setUp()

    def test_agent_init(self):
        self.assertIsNotNone(self.agent._wallet)
        self.assertIsNotNone(self.agent._identity)
        self.assertIsNotNone(self.agent._server)
        self.assertTrue(self.agent._dispatcher.contains(self.agent.address))
        self.assertTrue(isinstance(self.agent._resolver, GlobalResolver))

    def test_agent_host_binding(self):
        self.assertEqual(alice._server._host, "0.0.0.0")
        # forwarded headers are only trusted from loopback proxies by default
        self.assertEqual(alice._server._forwarded_allow_ips, "127.0.0.1,::1")
        local_agent = Agent(
            name="local", enable_agent_inspector=False, host="127.0.0.1"
        )
        self.assertEqual(local_agent._server._host, "127.0.0.1")
        proxied_agent = Agent(
            name="proxied",
            enable_agent_inspector=False,
            forwarded_allow_ips="10.0.0.5,10.0.0.6",
        )
        self.assertEqual(
            proxied_agent._server._forwarded_allow_ips, "10.0.0.5,10.0.0.6"
        )

    def test_agent_on_interval(self):
        @self.agent.on_interval(period=10)
        def _(_ctx: Context):
            pass

        interval = self.agent._protocol._interval_handlers[0]
        self.assertTrue(isinstance(interval[0], Callable))
        self.assertEqual(interval[1], 10)

    def test_agent_on_signed_message(self):
        @self.agent.on_message(Message)
        def _(_ctx: Context, _sender: str, _msg: Message):
            pass

        signed_msg_handlers = self.agent._protocol._signed_message_handlers
        unsigned_msg_handlers = self.agent._protocol._unsigned_message_handlers

        self.assertEqual(len(unsigned_msg_handlers), 0)
        self.assertEqual(len(signed_msg_handlers), 2)
        self.assertTrue(isinstance(signed_msg_handlers[MESSAGE_DIGEST], Callable))

    def test_agent_on_unsigned_message(self):
        @self.agent.on_message(Query, allow_unverified=True)
        def _(_ctx: Context, _sender: str, _msg: Query):
            pass

        signed_msg_handlers = self.agent._protocol._signed_message_handlers
        unsigned_msg_handlers = self.agent._protocol._unsigned_message_handlers

        self.assertEqual(len(unsigned_msg_handlers), 1)
        self.assertEqual(len(signed_msg_handlers), 2)
        self.assertTrue(isinstance(signed_msg_handlers[MESSAGE_DIGEST], Callable))
        self.assertTrue(isinstance(unsigned_msg_handlers[QUERY_DIGEST], Callable))

    def test_agent_on_startup_event(self):
        @self.agent.on_event("startup")
        def _(ctx: Context):
            ctx.storage.set("startup", True)

        startup_handlers = self.agent._on_startup
        self.assertEqual(len(startup_handlers), 1)
        self.assertTrue(isinstance(startup_handlers[0], Callable))
        self.assertIsNone(self.agent._storage.get("startup"))

    def test_agent_on_shutdown_event(self):
        @self.agent.on_event("shutdown")
        def _(ctx: Context):
            ctx.storage.set("startup", True)

        shutdown_handlers = self.agent._on_shutdown
        self.assertEqual(len(shutdown_handlers), 1)
        self.assertTrue(isinstance(shutdown_handlers[0], Callable))
        self.assertIsNone(self.agent._storage.get("shutdown"))

    def test_agent_on_rest_get(self):
        @self.agent.on_rest_get("/get", Response)
        def _(_ctx: Context):
            return {}

        rest_handlers = self.agent._server._rest_handler_map
        get_handlers = [
            handler for handler in rest_handlers.values() if handler.method == "GET"
        ]
        self.assertEqual(len(get_handlers), 1)

        handler = rest_handlers[(self.agent.address, "GET", "/get")]
        self.assertTrue(isinstance(handler, RestHandlerDetails))
        self.assertEqual(handler.method, "GET")
        self.assertIsNone(handler.request_model)
        self.assertEqual(handler.response_model, Response)
        self.assertIsNone(handler.allowed_networks)

    def test_agent_on_rest_get_allowed_networks(self):
        @self.agent.on_rest_get(
            "/get-allowed-networks", Response, allowed_networks=["10.0.0.0/8"]
        )
        def _(_ctx: Context):
            return {}

        handler = self.agent._server._rest_handler_map[
            (self.agent.address, "GET", "/get-allowed-networks")
        ]
        self.assertTrue(isinstance(handler, RestHandlerDetails))
        self.assertEqual(handler.allowed_networks, ["10.0.0.0/8"])

    def test_agent_on_rest_post(self):
        @self.agent.on_rest_post("/post", Message, Response)
        def _(_ctx: Context, _req: Message):
            return Response(response="test")

        rest_handlers = self.agent._server._rest_handler_map
        post_handlers = [
            handler for handler in rest_handlers.values() if handler.method == "POST"
        ]
        self.assertEqual(len(post_handlers), 1)

        handler = rest_handlers[(self.agent.address, "POST", "/post")]
        self.assertTrue(isinstance(handler, RestHandlerDetails))
        self.assertEqual(handler.method, "POST")
        self.assertEqual(handler.request_model, Message)
        self.assertEqual(handler.response_model, Response)
        self.assertIsNone(handler.allowed_networks)

    def test_agent_on_rest_post_allowed_networks(self):
        @self.agent.on_rest_post(
            "/post-allowed-networks", Message, Response, allowed_networks=["10.0.0.0/8"]
        )
        def _(_ctx: Context, _req: Message):
            return Response(response="test")

        handler = self.agent._server._rest_handler_map[
            (self.agent.address, "POST", "/post-allowed-networks")
        ]
        self.assertTrue(isinstance(handler, RestHandlerDetails))
        self.assertEqual(handler.allowed_networks, ["10.0.0.0/8"])

    def test_agent_on_rest_rejects_invalid_allowed_networks(self):
        # invalid networks are rejected when the decorator is applied
        for bad_networks in (["not-a-network"], ["10.0.0.5/8"]):
            with self.subTest(bad_networks=bad_networks):
                decorator = self.agent.on_rest_get(
                    "/get-bad-network", Response, allowed_networks=bad_networks
                )
                with self.assertRaises(ValueError):

                    @decorator
                    def _(_ctx: Context):
                        return {}
