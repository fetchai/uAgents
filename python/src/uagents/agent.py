"""Agent"""

import asyncio
import contextlib
import functools
import itertools
import logging
import os
import traceback
import uuid
from collections.abc import Iterator
from datetime import tzinfo
from typing import Any

import aiohttp
import requests
from cosmpy.aerial.client import LedgerClient
from cosmpy.aerial.wallet import LocalWallet, PrivateKey
from cosmpy.crypto.address import Address
from pydantic import ValidationError
from typing_extensions import deprecated
from uagents_core.config import AgentverseConfig
from uagents_core.events import (
    AgentBatchEvents,
    AgentEventsHandle,
    EventsDispatcher,
    SharedEventsDispatcher,
    dispatch_events,
    is_registered_on_agentverse,
)
from uagents_core.identity import Identity, derive_key_from_seed, is_user_address
from uagents_core.models import ErrorMessage, Model
from uagents_core.registration import AgentProfile, RegistrationRequest
from uagents_core.types import (
    AddressPrefix,
    AgentEndpoint,
    AgentInfo,
    AgentMetadata,
    AgentType,
)

from uagents.asgi import ALL_NETWORKS, ASGIServer, FORWARDED_ALLOW_IPS, HOST
from uagents.communication import Dispenser
from uagents.config import (
    AVERAGE_BLOCK_INTERVAL,
    LEDGER_PREFIX,
    MAINNET_PREFIX,
    REGISTRATION_RETRY_INTERVAL_SECONDS,
    REGISTRATION_UPDATE_INTERVAL_SECONDS,
    TESTNET_PREFIX,
    parse_agentverse_config,
    parse_endpoint_config,
)
from uagents.context import (
    Context,
    ContextFactory,
    ExternalContext,
    InternalContext,
)
from uagents.dispatch import Sink, dispatcher
from uagents.mailbox import (
    AgentverseConnectRequest,
    AgentverseDisconnectRequest,
    MailboxClient,
    RegistrationResponse,
    UnregistrationResponse,
    is_mailbox_agent,
    register_in_agentverse,
    unregister_in_agentverse,
)
from uagents.network import (
    InsufficientFundsError,
    get_almanac_contract,
    get_ledger,
    is_ledger_rpc_unavailable,
)
from uagents.protocol import Protocol
from uagents.registration import (
    AgentRegistrationPolicy,
    AgentStatusUpdate,
    BatchLedgerRegistrationPolicy,
    BatchRegistrationPolicy,
    DefaultBatchRegistrationPolicy,
    DefaultRegistrationPolicy,
    LedgerBasedRegistrationPolicy,
    update_agent_status,
)
from uagents.resolver import GlobalResolver, Resolver
from uagents.schedule import Cron
from uagents.storage import KeyValueStore, get_or_create_private_keys
from uagents.types import (
    AgentNetwork,
    EnvelopeHistory,
    EnvelopeHistoryEntry,
    EnvelopeHistoryResponse,
    EventCallback,
    IntervalCallback,
    JsonStr,
    MessageCallback,
    MsgInfo,
    RestGetHandler,
    RestHandler,
    RestHandlerMap,
    RestMethod,
    RestPostHandler,
)
from uagents.utils import get_logger, set_global_log_level


def _default_event_loop(
    loop: asyncio.AbstractEventLoop | None,
) -> asyncio.AbstractEventLoop:
    """Resolve the event loop for Agent/Bureau construction.

    Agent and Bureau need a loop during synchronous __init__ (ASGIServer, create_task).
    Historically, asyncio.get_event_loop() implicitly created a main-thread loop when none
    existed (Python 3.10-3.13). Python 3.14+ raises RuntimeError instead.

    Order: honor explicit loop=, reuse the thread's loop if set and open, else create one
    and register it via set_event_loop() so later get_event_loop() calls on this thread work.
    If the thread default exists but is closed (e.g. after Agent.run()), create a new loop.
    """
    if loop is not None:
        return loop
    try:
        existing = asyncio.get_event_loop()
    except RuntimeError:
        existing = None
    if existing is None or existing.is_closed():
        new_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(new_loop)
        return new_loop
    return existing


def _clear_thread_loop_default(closed_loop: asyncio.AbstractEventLoop) -> None:
    """Clear the thread default if it still references a loop we just closed."""
    try:
        if asyncio.get_event_loop() is closed_loop:
            asyncio.set_event_loop(None)
    except RuntimeError:
        pass


async def _run_interval(
    func: IntervalCallback,
    logger: logging.Logger,
    context_factory: ContextFactory,
    delays: Iterator[float],
) -> None:
    """
    Run the provided interval callback function after each of the given delays.

    Args:
        func (IntervalCallback): The interval callback function to run.
        logger (logging.Logger): The logger instance for logging interval handler activities.
        context_factory (ContextFactory): The factory function for creating the context.
        delays (Iterator[float]): The time in seconds to wait before each run.
    """
    for delay in delays:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return

        try:
            ctx = context_factory()
            await asyncio.shield(func(ctx))
        except asyncio.CancelledError:
            return
        except OSError as ex:
            logger.exception(f"OS Error in interval handler: {ex}")
        except RuntimeError as ex:
            logger.exception(f"Runtime Error in interval handler: {ex}")
        except Exception as ex:
            logger.exception(f"Exception in interval handler: {ex}")


async def _send_error_message(ctx: Context, destination: str, msg: ErrorMessage):
    """
    Send an error message to the specified destination.

    Args:
        ctx (Context): The context for the agent.
        destination (str): The destination address to send the error message to.
        msg (ErrorMessage): The error message to send.
    """
    await ctx.send(destination=destination, message=msg)


class AgentRepresentation:
    """
    Represents an agent in the context of a message.

    Attributes:
        _address (str): The address of the agent.
        _name (str | None): The name of the agent.
        _identity (Identity): The identity of the agent.

    Properties:
        name (str): The name of the agent.
        address (str): The address of the agent.
        identifier (str): The agent's address and network prefix.
        identity (Identity): The identity of the agent.
    """

    def __init__(
        self,
        address: str,
        name: str | None,
        identity: Identity,
        prefix: AddressPrefix,
    ) -> None:
        """
        Initialize the AgentRepresentation instance.

        Args:
            address (str): The address of the context.
            name (str | None): The optional name associated with the context.
            identity (Identity): The identity of the agent.
            prefix (AddressPrefix): The address prefix for the agent's network.
        """
        self._address = address
        self._name = name
        self._identity = identity
        self._prefix = prefix

    @property
    def name(self) -> str:
        """
        Get the name associated with the context or a truncated address if name is None.

        Returns:
            str: The name or truncated address.
        """
        if self._name is not None:
            return self._name
        return self._address[:10]

    @property
    def address(self) -> str:
        """
        Get the address of the context.

        Returns:
            str: The address of the context.
        """
        return self._address

    @property
    def identifier(self) -> str:
        """
        Get the address of the agent used for communication including the network prefix.

        Returns:
            str: The agent's address and network prefix.
        """
        return self._prefix + "://" + self._address

    @property
    def identity(self) -> Identity:
        """
        Get the identity of the agent.

        Returns:
            Identity: The identity of the agent.
        """
        return self._identity


class Agent(Sink):
    """
    An agent that interacts within a communication environment.

    Attributes:
        _name (str): The name of the agent.
        _port (int): The port on which the agent's server runs.
        _background_tasks (set[asyncio.Task]): Set of background tasks associated with the agent.
        _resolver (Resolver): The resolver for agent communication.
        _loop (asyncio.AbstractEventLoop): The asyncio event loop used by the agent.
        _logger: The logger instance for logging agent activities.
        _endpoints (list[AgentEndpoint]): List of endpoints at which the agent is reachable.
        _use_mailbox (bool): Indicates if the agent uses a mailbox for communication.
        _agentverse (AgentverseConfig): Agentverse configuration settings.
        _mailbox_client (MailboxClient): The client for interacting with the agentverse mailbox.
        _ledger: The client for interacting with the blockchain ledger.
        _almanac_contract: The almanac contract for registering agent addresses to endpoints.
        _storage: Key-value store for agent data storage.
        _interval_handlers (list[tuple[IntervalCallback, float | Cron]]): List of interval
        handlers and their periods or cron schedules.
        _interval_messages (set[str]): Set of message digests that may be sent by interval tasks.
        _signed_message_handlers (dict[str, MessageCallback]): Handlers for signed messages.
        _unsigned_message_handlers (dict[str, MessageCallback]): Handlers for
        unsigned messages.
        _message_history (EnvelopeHistory): History of messages received by the agent.
        _models (dict[str, type[Model]]): Dictionary mapping supported message digests to messages.
        _replies (dict[str, dict[str, type[Model]]]): Dictionary of allowed replies for each type
        of incoming message.
        _queries (dict[tuple[str, uuid.UUID], asyncio.Future]): Dictionary mapping query
        (sender, session) pairs to their response Futures.
        _dispatcher: The dispatcher for internal handling/sorting of messages.
        _dispenser: The dispatcher for external message handling.
        _message_queue: Asynchronous queue for incoming messages.
        _message_tasks: A set for storing message handler tasks
            to prevent the GC from deleting them.
        _handle_messages_concurrently (bool): Whether to handle incoming messages concurrently.
        _on_startup (list[Callable]): List of functions to run on agent startup.
        _on_shutdown (list[Callable]): List of functions to run on agent shutdown.
        _version (str): The version of the agent.
        _protocol (Protocol): The internal agent protocol consisting of all interval and message
        handlers assigned with agent decorators.
        protocols (dict[str, Protocol]): Dictionary mapping all supported protocol digests to their
        corresponding protocols.
        _ctx (Context): The context for agent interactions.
        _network (str): The network to use for the agent ('mainnet' or 'testnet').
        _prefix (str): The address prefix for the agent (determined by the network).
        _enable_agent_inspector (bool): Enable the agent inspector REST endpoints.
        _metadata (dict[str, Any]): Metadata associated with the agent.
        _readme (str | None): The agent's README file.
        _avatar_url (str | None): The URL for the agent's avatar image on Agentverse.
        _banner_url (str | None): The URL for the agent's profile banner image on Agentverse.

    Properties:
        name (str): The name of the agent.
        address (str): The address of the agent used for communication.
        identifier (str): The Agent Identifier, including network prefix and address.
        wallet (LocalWallet): The agent's wallet for transacting on the ledger.
        storage (KeyValueStore): The key-value store for storage operations.
        agentverse (AgentverseConfig): The agentverse configuration for the agent.
        mailbox_client (MailboxClient): The client for interacting with the agentverse mailbox.
        protocols (dict[str, Protocol]): Dictionary mapping all supported protocol digests to their
        corresponding protocols.
        metadata (dict[str, Any] | None): Metadata associated with the agent.
    """

    def __init__(
        self,
        name: str | None = None,
        port: int | None = None,
        seed: str | None = None,
        endpoint: str | list[str] | dict[str, dict] | None = None,
        agentverse: str | dict[str, str] | None = None,
        mailbox: bool = False,
        proxy: bool = False,
        resolve: Resolver | None = None,
        registration_policy: AgentRegistrationPolicy | None = None,
        wallet_key_derivation_index: int = 0,
        max_resolver_endpoints: int | None = None,
        version: str | None = None,
        network: AgentNetwork = "mainnet",
        loop: asyncio.AbstractEventLoop | None = None,
        log_level: int | str = logging.INFO,
        enable_agent_inspector: bool = True,
        metadata: dict[str, Any] | None = None,
        readme_path: str | None = None,
        description: str | None = None,
        handle: str | None = None,
        avatar_url: str | None = None,
        banner_url: str | None = None,
        publish_agent_details: bool = True,
        store_message_history: bool = False,
        handle_messages_concurrently: bool = False,
        shutdown_timeout: float = 60.0,
        mark_inactive_on_shutdown: bool = True,
        report_events: bool = True,
        host: str = HOST,
        forwarded_allow_ips: str = FORWARDED_ALLOW_IPS,
    ):
        """
        Initialize an Agent instance.

        Args:
            name (str | None): The name of the agent.
            port (int | None): The port on which the agent's server will run.
            seed (str | None): The seed for generating keys.
            endpoint (str | list[str] | dict[str, dict] | None): The endpoint configuration.
            agentverse (str | dict[str, str] | None): The agentverse configuration.
            mailbox (bool): True if the agent will receive messages via an Agentverse mailbox.
            proxy (bool): True if the agent will receive messages via an Agentverse proxy endpoint.
            resolve (Resolver | None): The resolver to use for agent communication.
            registration_policy (AgentRegistrationPolicy | None): The agent registration policy.
            wallet_key_derivation_index (int): The index used for deriving the wallet key.
            max_resolver_endpoints (int | None): The maximum number of endpoints to resolve.
            version (str | None): The version of the agent.
            network (Literal["mainnet", "testnet"]): The network to use for the agent.
            loop (asyncio.AbstractEventLoop | None): The asyncio event loop to use.
            log_level (int | str): The logging level for the agent.
            enable_agent_inspector (bool): Enable the agent inspector for debugging.
            metadata (dict[str, Any] | None): Optional metadata to include in the agent object.
            readme_path (str | None): The path to the agent's README file.
            description (str | None): A short description of the agent.
            handle (str | None): A unique handle for the agent on Agentverse.
            avatar_url (str | None): The URL for the agent's avatar image on Agentverse.
            banner_url (str | None): The URL for the agent's profile banner image on Agentverse.
            publish_agent_details (bool): Publish agent details to Agentverse on connection via
            local agent inspector.
            store_message_history (bool): Store the message history for the agent.
            handle_messages_concurrently (bool): Whether to handle incoming messages concurrently.
            shutdown_timeout (float): Maximum time in seconds to wait for tasks to complete during
            graceful shutdown. Defaults to 60.0 seconds.
            mark_inactive_on_shutdown (bool): Whether to mark the agent as inactive in Almanac
            during shutdown. Set to False for deployments where a new instance replaces this one
            (e.g., Kubernetes rolling updates). Defaults to True.
            report_events (bool): Whether to report lifecycle, message, and error telemetry
            events to Agentverse. Events are only sent if the agent is also registered on
            Agentverse (resolved at startup). Defaults to True.
            host (str): The host address the agent's server binds to. Defaults to all
                interfaces ("0.0.0.0"); use "127.0.0.1" to only accept local loopback
                connections.
            forwarded_allow_ips (str): Comma-separated list of proxy IP
                addresses whose X-Forwarded-For headers are trusted when deriving
                the client address. Defaults to the loopback addresses only
                ("127.0.0.1,::1"); this explicitly overrides uvicorn's
                FORWARDED_ALLOW_IPS environment variable. Set this only when
                the agent runs behind a trusted reverse proxy.
        """
        self._init_done = False
        self._name = name
        self._port = port or 8000
        self._host = host
        self._forwarded_allow_ips = forwarded_allow_ips

        # See _default_event_loop: required at init time, not only in run() (Python 3.14+).
        self._loop = _default_event_loop(loop)

        # initialize wallet and identity
        self._initialize_wallet_and_identity(seed, name, wallet_key_derivation_index)
        if log_level != logging.INFO:
            set_global_log_level(log_level)
        self._logger = get_logger(self.name, level=log_level)

        self._agentverse = parse_agentverse_config(agentverse)

        # configure endpoints and mailbox
        self._endpoints: list[AgentEndpoint] = parse_endpoint_config(
            endpoint, self._agentverse, mailbox, proxy, self._logger
        )

        self._use_mailbox = is_mailbox_agent(self._endpoints, self._agentverse)
        if self._use_mailbox:
            self._mailbox_client = MailboxClient(
                self._identity, self._agentverse, self._logger
            )
        else:
            self._mailbox_client = None

        self._almanac_api_url = self._agentverse.almanac_api
        self._resolver = resolve or GlobalResolver(
            max_endpoints=max_resolver_endpoints,
            almanac_api_url=self._almanac_api_url,
        )

        self._ledger = get_ledger(network)
        self._almanac_contract = get_almanac_contract(network)
        self._storage = KeyValueStore(self.address[0:16])
        self._interval_handlers: list[tuple[IntervalCallback, float | Cron]] = []
        self._interval_messages: set[str] = set()
        self._signed_message_handlers: dict[str, MessageCallback] = {}
        self._unsigned_message_handlers: dict[str, MessageCallback] = {}
        self._rest_handlers: RestHandlerMap = {}
        self._models: dict[str, type[Model]] = {}
        self._replies: dict[str, dict[str, type[Model]]] = {}
        self._queries: dict[tuple[str, uuid.UUID], asyncio.Future] = {}
        self._dispatcher = dispatcher
        self._message_history: EnvelopeHistory | None = (
            EnvelopeHistory(
                storage=self._storage,
                use_cache=enable_agent_inspector,
                use_storage=store_message_history,
                logger=self._logger,
            )
            if enable_agent_inspector or store_message_history
            else None
        )
        self._dispenser = Dispenser()
        self._message_queue = asyncio.Queue()
        self._message_tasks: set[asyncio.Task] = set()
        self._interval_tasks: set[asyncio.Task] = set()
        self._rest_tasks: set[asyncio.Task] = set()
        self._registration_task: asyncio.Task | None = None
        self._dispenser_task: asyncio.Task | None = None
        self._message_queue_task: asyncio.Task | None = None
        self._handle_messages_concurrently = handle_messages_concurrently
        self._shutdown_timeout = shutdown_timeout
        self._mark_inactive_on_shutdown = mark_inactive_on_shutdown
        self._report_events = report_events
        self._events_enabled = False
        self._events_dispatcher: EventsDispatcher | AgentEventsHandle | None = None
        self._on_startup = []
        self._on_shutdown = []
        self._network = network
        self._prefix: AddressPrefix = (
            MAINNET_PREFIX if network == "mainnet" else TESTNET_PREFIX
        )
        self._version = version or "0.1.0"
        self._registration_policy = registration_policy or None

        if self._registration_policy is None:
            self._registration_policy = DefaultRegistrationPolicy(
                ledger=self._ledger,
                wallet=self._wallet,
                almanac_contract=self._almanac_contract,
                testnet=self._network == "testnet",
                almanac_api=self._almanac_api_url,
            )
        self._metadata = self._initialize_metadata(metadata)
        if readme_path:
            path = os.path.join(os.getcwd(), readme_path)
            if os.path.isdir(readme_path):
                path = os.path.join(readme_path, "README.md")
            with open(path) as f:
                self._readme = f.read()
        else:
            self._readme = None
        self._description = description
        self._avatar_url = avatar_url
        self._banner_url = banner_url
        self._publish_agent_details = publish_agent_details
        self._handle = handle

        # keep track of supported protocols
        self.protocols: dict[str, Protocol] = {}

        # initialize the internal agent protocol
        self._protocol = Protocol(name=self._name, version=self._version)

        # register with the dispatcher
        self._dispatcher.register(self.address, self)

        self._server = ASGIServer(
            port=self._port,
            loop=self._loop,
            queries=self._queries,
            logger=self._logger,
            host=self._host,
            forwarded_allow_ips=self._forwarded_allow_ips,
        )

        # define default error message handler
        @self.on_message(ErrorMessage)
        async def _handle_error_message(ctx: Context, sender: str, msg: ErrorMessage):
            ctx.logger.warning(f"Received error message from {sender}: {msg.error}")

        # define default rest message handlers if agent inspector is enabled
        if enable_agent_inspector:

            @self.on_rest_get("/agent_info", AgentInfo, allowed_networks=ALL_NETWORKS)  # type: ignore
            async def _handle_get_info(_ctx: Context) -> AgentInfo:
                return AgentInfo(
                    address=self.address,
                    prefix=self._prefix,
                    endpoints=self._endpoints,
                    protocols=list(self.protocols.keys()),
                    metadata=self.metadata,
                    agent_type=self.agent_type,
                    port=self._port,
                )

            @self.on_rest_get("/messages", EnvelopeHistoryResponse)  # type: ignore
            async def _handle_get_messages(
                _ctx: Context,
            ) -> None | EnvelopeHistoryResponse:
                if self._message_history is None:
                    return None
                return self._message_history.get_cached_messages()

            @self.on_rest_post(
                "/connect", AgentverseConnectRequest, RegistrationResponse
            )
            async def _handle_connect(
                _ctx: Context, request: AgentverseConnectRequest
            ) -> RegistrationResponse:
                profile = self._build_registration_profile()
                registration_data = RegistrationRequest(
                    address=self.address,
                    name=self.name,
                    handle=self._handle,
                    url=request.endpoint,
                    profile=profile,
                    endpoints=self._endpoints,
                    protocols=list(self.protocols.keys()),
                    metadata=self.metadata,
                )
                return await register_in_agentverse(
                    request=request,
                    identity=self._identity,
                    prefix=self._prefix,
                    agentverse=self._agentverse,
                    agent_details=registration_data,
                )

            @self.on_rest_post(
                "/disconnect", AgentverseDisconnectRequest, UnregistrationResponse
            )
            async def _handle_disconnect(
                _ctx: Context, request: AgentverseDisconnectRequest
            ) -> UnregistrationResponse:
                return await unregister_in_agentverse(
                    request=request,
                    agent_address=self.address,
                    agentverse=self._agentverse,
                )

        self._enable_agent_inspector = enable_agent_inspector

        self._init_done = True

    def _build_registration_profile(self) -> AgentProfile:
        """Build the Agentverse profile payload for registration and connect."""
        if not self._publish_agent_details:
            return AgentProfile()
        return AgentProfile(
            description=self._description or "",
            readme=self._readme or "",
            avatar_url=self._avatar_url or "",
            banner_url=self._banner_url or "",
        )

    def _build_context(self) -> InternalContext:
        """
        An internal method to build the context for the agent.

        Returns:
            InternalContext: The internal context for the agent.
        """
        return InternalContext(
            agent=AgentRepresentation(
                address=self.address,
                name=self._name,
                identity=self._identity,
                prefix=self._prefix,
            ),
            storage=self._storage,
            ledger=self._ledger,
            resolver=self._resolver,
            dispenser=self._dispenser,
            interval_messages=self._interval_messages,
            logger=self._logger,
            message_history=self._message_history,
            events_dispatcher=self._events_dispatcher,
        )

    def _initialize_wallet_and_identity(
        self, seed: str | None, name: str | None, wallet_key_derivation_index: int = 0
    ):
        """
        Initialize the wallet and identity for the agent.

        If seed is provided, the identity and wallet are derived from the seed.
        If seed is not provided, they are either generated or fetched based on the provided name.

        Args:
            seed (str or None): The seed for generating keys.
            name (str or None): The name of the agent.
            wallet_key_derivation_index (int): The index for deriving the wallet key.
        """
        if seed is None:
            if name is None:
                self._wallet = LocalWallet.generate()
                self._identity = Identity.generate()
            else:
                identity_key, wallet_key = get_or_create_private_keys(name)
                self._wallet = LocalWallet(PrivateKey(wallet_key))
                self._identity = Identity.from_string(identity_key)
        else:
            self._identity = Identity.from_seed(seed, 0)
            self._wallet = LocalWallet(
                PrivateKey(
                    derive_key_from_seed(
                        seed, LEDGER_PREFIX, wallet_key_derivation_index
                    )
                ),
                prefix=LEDGER_PREFIX,
            )
        if name is None:
            self._name = self.address[0:16]

    def _initialize_metadata(self, metadata: dict[str, Any] | None) -> dict[str, Any]:
        """
        Initialize the metadata for the agent.

        Args:
            metadata (metadata: dict[str, Any] | None): The metadata to include in the agent object.

        Returns:
            dict[str, Any]: The filtered metadata.
        """
        if not metadata:
            return {}

        try:
            model = AgentMetadata.model_validate(metadata)
            validated_metadata = model.model_dump(exclude_unset=True)
        except ValidationError as e:
            self._logger.error(e)
            raise RuntimeError("Invalid metadata provided for agent.") from None

        return validated_metadata

    @property
    def name(self) -> str:
        """
        Get the name of the agent.

        Returns:
            str: The name of the agent.
        """
        return self._name or self.address[0:16]

    @property
    def address(self) -> str:
        """
        Get the address of the agent used for communication.

        Returns:
            str: The agent's address.
        """
        return self._identity.address

    @property
    def identifier(self) -> str:
        """
        Get the Agent Identifier, including network prefix and address.

        Returns:
            str: The agent's identifier.
        """
        return self._prefix + "://" + self._identity.address

    @property
    def wallet(self) -> LocalWallet:
        """
        Get the wallet of the agent.

        Returns:
            LocalWallet: The agent's wallet.
        """
        return self._wallet

    @property
    def ledger(self) -> LedgerClient:
        """
        Get the ledger of the agent.

        Returns:
            LedgerClient: The agent's ledger
        """
        return self._ledger

    @property
    def storage(self) -> KeyValueStore:
        """
        Get the key-value store used by the agent for data storage.

        Returns:
            KeyValueStore: The key-value store instance.
        """
        return self._storage

    @property
    def agentverse(self) -> AgentverseConfig:
        """
        Get the agentverse configuration of the agent.

        Returns:
            dict[str, str]: The agentverse configuration.
        """
        return self._agentverse

    @property
    def mailbox_client(self) -> MailboxClient | None:
        """
        Get the mailbox client used by the agent for mailbox communication.

        Returns:
            MailboxClient | None: The mailbox client instance.
        """
        return self._mailbox_client

    @property
    def balance(self) -> int:
        """
        Get the balance of the agent.

        Returns:
            int: Bank balance.
        """
        return self.ledger.query_bank_balance(Address(self.wallet.address()))

    @property
    def agent_type(self) -> AgentType:
        """
        Get the type of the agent.

        Returns:
            AgentType: The type of the agent.
        """
        endpoints = [ep.url for ep in self._endpoints]
        if self.agentverse.mailbox_endpoint in endpoints:
            return "mailbox"
        elif self.agentverse.proxy_endpoint in endpoints:
            return "proxy"
        return "custom"

    @property
    def info(self) -> AgentInfo:
        """
        Get basic information about the agent.

        Returns:
            AgentInfo: The agent's address, endpoints, protocols, and metadata.
        """
        return AgentInfo(
            address=self.address,
            prefix=self._prefix,
            endpoints=self._endpoints,
            protocols=list(self.protocols.keys()),
            metadata=self.metadata,
            agent_type=self.agent_type,
            port=self._port,
        )

    @property
    def metadata(self) -> dict[str, Any]:
        """
        Get the metadata associated with the agent.

        Returns:
            dict[str, Any]: The metadata associated with the agent.
        """
        return self._metadata

    @agentverse.setter
    def agentverse(self, config: str | dict[str, str]):
        """
        set the agentverse configuration for the agent.

        Args:
            config (str | dict[str, str]): The new agentverse configuration.
        """
        self._agentverse = parse_agentverse_config(config)

    def sign(self, data: bytes) -> str:
        """
        Sign the provided data.

        Args:
            data (bytes): The data to be signed.

        Returns:
            str: The signature of the data.
        """
        return self._identity.sign(data)

    def sign_digest(self, digest: bytes) -> str:
        """
        Sign the provided digest.

        Args:
            digest (bytes): The digest to be signed.

        Returns:
            str: The signature of the digest.
        """
        return self._identity.sign_digest(digest)

    def update_endpoints(self, endpoints: list[AgentEndpoint]):
        """
        Update the list of endpoints.

        Args:
            endpoints (list[AgentEndpoint]): list of endpoint dictionaries.
        """
        self._endpoints = endpoints

    def update_loop(self, loop):
        """
        Update the event loop.

        Args:
            loop: The event loop.
        """
        self._loop = loop

    def update_queries(self, queries):
        """
        Update the queries attribute.

        Args:
            queries: The queries attribute.
        """
        self._queries = queries

    def update_registration_policy(self, policy: AgentRegistrationPolicy):
        """
        Update the registration policy.

        Args:
            policy: The registration policy.
        """
        self._registration_policy = policy

    async def register(self):
        """
        Register with the Almanac contract.

        This method checks for registration conditions and performs registration
        if necessary.

        """
        assert self._registration_policy is not None, "Agent has no registration policy"

        await self._registration_policy.register(
            self.identifier,
            self._identity,
            list(self.protocols.keys()),
            self._endpoints,
            self._metadata,
        )

    async def _schedule_registration(self):
        """
        Execute the registration loop.

        This method registers with the Almanac contract and schedules the next
        registration.
        """
        try:
            while True:
                time_until_next_registration = REGISTRATION_UPDATE_INTERVAL_SECONDS
                try:
                    await self.register()
                except InsufficientFundsError:
                    time_until_next_registration = 2 * AVERAGE_BLOCK_INTERVAL
                except Exception as ex:
                    if is_ledger_rpc_unavailable(ex):
                        self._logger.warning(
                            "Ledger network unavailable. Registration will retry later"
                        )
                        self._logger.debug(ex)
                    else:
                        self._logger.exception(f"Failed to register: {ex}")
                    time_until_next_registration = REGISTRATION_RETRY_INTERVAL_SECONDS

                await asyncio.sleep(time_until_next_registration)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            self._logger.info("Stopping registration loop.")

    def on_interval(
        self,
        period: float,
        messages: type[Model] | set[type[Model]] | None = None,
    ):
        """
        Decorator to register an interval handler for the provided period.

        Args:
            period (float): The interval period.
            messages (type[Model] | set[type[Model]] | None): Optional message types.

        Returns:
            Callable: The decorator function for registering interval handlers.
        """
        return self._protocol.on_interval(period, messages)

    def on_schedule(
        self,
        cron: str,
        tz: str | tzinfo | None = None,
        messages: type[Model] | set[type[Model]] | None = None,
    ):
        """
        Decorator to register a handler that runs on a cron schedule.

        Args:
            cron (str): The cron expression, e.g. "*/5 * * * *" for every 5 minutes.
            tz (str | tzinfo | None): The timezone to evaluate the schedule in, e.g.
            "Europe/London". Defaults to UTC.
            messages (type[Model] | set[type[Model]] | None): Optional message types.

        Returns:
            Callable: The decorator function for registering scheduled handlers.
        """
        return self._protocol.on_schedule(cron, tz, messages)

    @deprecated(
        "on_query is deprecated and will be removed in a future release, use on_rest instead."
    )
    def on_query(
        self,
        model: type[Model],
        replies: type[Model] | set[type[Model]] | None = None,
    ):
        """
        set up a query event with a callback.

        Args:
            model (type[Model]): The query model.
            replies (type[Model] | set[type[Model]] | None): Optional reply models.

        Returns:
            Callable: The decorator function for registering query handlers.
        """
        return self._protocol.on_query(model, replies)

    def on_message(
        self,
        model: type[Model],
        replies: type[Model] | set[type[Model]] | None = None,
        allow_unverified: bool = False,
    ):
        """
        Decorator to register an message handler for the provided message model.

        Args:
            model (type[Model]): The message model.
            replies (type[Model] | set[type[Model]] | None): Optional reply models.
            allow_unverified (bool): Allow unverified messages.

        Returns:
            Callable: The decorator function for registering message handlers.
        """
        return self._protocol.on_message(model, replies, allow_unverified)

    def on_event(self, event_type: str):
        """
        Decorator to register an event handler for a specific event type.

        Args:
            event_type (str): The type of event.

        Returns:
            Callable: The decorator function for registering event handlers.
        """

        def decorator_on_event(func: EventCallback) -> EventCallback:
            """
            Decorator function to register an event handler for a specific event type.

            Args:
                func (EventCallback): The event handler function.

            Returns:
                EventCallback: The decorated event handler function.
            """

            @functools.wraps(func)
            def handler(*args, **kwargs):
                return func(*args, **kwargs)

            self._add_event_handler(event_type, func)

            return handler

        return decorator_on_event

    def _on_rest(
        self,
        method: RestMethod,
        endpoint: str,
        request: type[Model] | None,
        response: type[Model],
        allowed_networks: list[str] | None = None,
    ):
        if self._init_done and self._server.has_rest_endpoint(method, endpoint):
            self._logger.warning(
                f"Discarding duplicate REST endpoint: {method} {endpoint}"
            )
            return lambda func: func

        def decorator_on_rest(func: RestHandler):
            @functools.wraps(RestGetHandler if method == "GET" else RestPostHandler)  # type: ignore
            def handler(*args, **kwargs):
                return func(*args, **kwargs)

            self._rest_handlers[(method, endpoint)] = handler

            self._server.add_rest_endpoint(
                self.address,
                method,
                endpoint,
                request,
                response,
                allowed_networks=allowed_networks,
            )

            return handler

        return decorator_on_rest

    def on_rest_get(
        self,
        endpoint: str,
        response: type[Model],
        allowed_networks: list[str] | None = None,
    ):
        """Add a handler for a GET REST endpoint.

        Args:
            endpoint (str): The path of the endpoint.
            response (type[Model]): The model defining the response schema.
            allowed_networks (list[str] | None): Additional networks (in CIDR
                notation or as single IP addresses) whose clients may access
                the endpoint, on top of loopback clients, which can always
                access it. Defaults to None, meaning the endpoint can only be
                reached from the local machine.
        """
        return self._on_rest(
            "GET", endpoint, None, response, allowed_networks=allowed_networks
        )

    def on_rest_post(
        self,
        endpoint: str,
        request: type[Model],
        response: type[Model],
        allowed_networks: list[str] | None = None,
    ):
        """Add a handler for a POST REST endpoint.

        Args:
            endpoint (str): The path of the endpoint.
            request (type[Model]): The model defining the request schema.
            response (type[Model]): The model defining the response schema.
            allowed_networks (list[str] | None): Additional networks (in CIDR
                notation or as single IP addresses) whose clients may access
                the endpoint, on top of loopback clients, which can always
                access it. Defaults to None, meaning the endpoint can only be
                reached from the local machine.
        """
        return self._on_rest(
            "POST", endpoint, request, response, allowed_networks=allowed_networks
        )

    def _add_event_handler(
        self,
        event_type: str,
        func: EventCallback,
    ) -> None:
        """
        Add an event handler function to the specified event type.

        Args:
            event_type (str): The type of event.
            func (EventCallback): The event handler function.
        """
        if event_type == "startup":
            self._on_startup.append(func)
        elif event_type == "shutdown":
            self._on_shutdown.append(func)

    def include(self, protocol: Protocol, publish_manifest: bool = False):
        """
        Include a protocol into the agent's capabilities.

        Args:
            protocol (Protocol): The protocol to include.
            publish_manifest (bool): Flag to publish the protocol's manifest.

        Raises:
            RuntimeError: If a duplicate model, signed message handler, message handler
            is encountered, or protocol fails verification.
        """
        if not protocol.verify():
            raise RuntimeError(
                f"Protocol {protocol.canonical_name} failed verification"
            )

        for func, period in protocol.intervals:
            self._interval_handlers.append((func, period))

        self._interval_messages.update(protocol.interval_messages)

        for schema_digest in protocol.models:
            if schema_digest in self._models:
                raise RuntimeError("Unable to register duplicate model")
            if schema_digest in self._signed_message_handlers:
                raise RuntimeError("Unable to register duplicate message handler")
            if schema_digest in protocol.signed_message_handlers:
                self._signed_message_handlers[schema_digest] = (
                    protocol.signed_message_handlers[schema_digest]
                )
            elif schema_digest in protocol.unsigned_message_handlers:
                self._unsigned_message_handlers[schema_digest] = (
                    protocol.unsigned_message_handlers[schema_digest]
                )
            else:
                raise RuntimeError("Unable to lookup up message handler in protocol")

            self._models[schema_digest] = protocol.models[schema_digest]

            if schema_digest in protocol.replies:
                self._replies[schema_digest] = protocol.replies[schema_digest]

        if protocol.digest is not None:
            self.protocols[protocol.digest] = protocol

        if publish_manifest:
            self._loop.create_task(self.publish_manifest(protocol.manifest()))

    async def publish_manifest(self, manifest: dict[str, Any]) -> None:
        """
        Publish a protocol manifest to the Almanac service.

        Args:
            manifest (dict[str, Any]): The protocol manifest.
        """
        try:
            async with (
                aiohttp.ClientSession() as session,
                session.post(
                    url=f"{self._agentverse.almanac_api}/manifests",
                    json=manifest,
                ) as response,
            ):
                if response.status == 200:
                    self._logger.info(
                        f"Manifest published successfully: {manifest['metadata']['name']}"
                    )
                else:
                    self._logger.warning(
                        f"Unable to publish manifest: {await response.text()}"
                    )
        except aiohttp.ClientError as ex:
            self._logger.warning(f"Unable to publish manifest: {ex}")

    async def handle_message(
        self, sender, schema_digest: str, message: JsonStr, session: uuid.UUID
    ):
        """
        Handle an incoming message.

        Args:
            sender: The sender of the message.
            schema_digest (str): The digest of the message schema.
            message (JsonStr): The message content in JSON format.
            session (uuid.UUID): The session UUID.
        """
        await self._message_queue.put((schema_digest, sender, message, session))

    async def handle_rest(
        self, method: RestMethod, endpoint: str, message: Model | None
    ) -> dict[str, Any] | Model | None:
        """
        Handle a REST request.

        Args:
            method (RestMethod): The REST method.
            endpoint (str): The REST endpoint.
            message (Model): The message content.
        """
        handler = self._rest_handlers.get((method, endpoint))
        if not handler:
            return None

        args = []
        args.append(self._build_context())
        if message:
            args.append(message)

        task = asyncio.create_task(handler(*args))  # type: ignore
        self._rest_tasks.add(task)
        task.add_done_callback(self._rest_tasks.discard)

        return await task

    async def _update_agent_status(self, active: bool):
        """Update agent registration status."""
        try:
            status = AgentStatusUpdate(
                agent_identifier=self.identifier, is_active=active
            )
            status.sign(self._identity)
            await update_agent_status(status, self._almanac_api_url)
            label = "active" if active else "inactive"
            self._logger.info(f"Agent registration status updated to {label}")
        except Exception as ex:
            self._logger.exception(f"Failed to update agent registration status: {ex}")

    async def _resolve_events_enabled(self) -> None:
        """
        Resolve whether telemetry events should be reported for this agent.

        Events are enabled only if the `report_events` toggle is on AND the agent
        is registered on Agentverse. Fails closed on any error.
        """
        if not self._report_events:
            self._events_enabled = False
            return
        self._events_enabled = await is_registered_on_agentverse(
            self._identity, self._agentverse
        )

    def _report_message_received(self, session: uuid.UUID, sender: str) -> None:
        """Report a `message` telemetry event for an inbound message."""
        if self._events_dispatcher is not None:
            self._events_dispatcher.report_message("received", sender, session)

    def _report_handler_error(self, ex: Exception) -> None:
        """Report an `error` telemetry event for a message-handler failure."""
        if self._events_dispatcher is not None:
            self._events_dispatcher.report_exception(
                ex, traceback.format_exc(), category="user"
            )

    async def run_shutdown_tasks(self):
        """Perform shutdown actions."""
        if self._events_enabled:
            await dispatch_events(
                self._identity,
                self._agentverse,
                AgentBatchEvents.from_message("Agent Stopped"),
                logger=self._logger,
            )
        for handler in self._on_shutdown:
            try:
                ctx = self._build_context()
                await handler(ctx)
            except OSError as ex:
                self._logger.exception(f"OS Error in shutdown handler: {ex}")
            except RuntimeError as ex:
                self._logger.exception(f"Runtime Error in shutdown handler: {ex}")
            except Exception as ex:
                self._logger.exception(f"Exception in shutdown handler: {ex}")

    async def _shutdown(self, tasks: list[asyncio.Task]):
        """Perform graceful agent shutdown."""
        # Stop the registration loop
        if self._registration_task:
            self._registration_task.cancel()
            await asyncio.gather(self._registration_task, return_exceptions=True)

        # Register as inactive in the Almanac (if configured)
        if self._mark_inactive_on_shutdown:
            await self._update_agent_status(active=False)

        # Cancel mailbox and server tasks to stop receiving new messages
        main_tasks = [t for t in tasks if not t.done()]
        for task in main_tasks:
            task.cancel()
        await asyncio.gather(*main_tasks, return_exceptions=True)

        # Cancel message queue processor (will drain remaining messages)
        if self._message_queue_task and not self._message_queue_task.done():
            self._message_queue_task.cancel()
            await asyncio.gather(self._message_queue_task, return_exceptions=True)

        # Cancel interval tasks
        for task in self._interval_tasks:
            task.cancel()

        # Wait for in-progress handlers to complete
        all_handler_tasks = list(
            self._rest_tasks | self._message_tasks | self._interval_tasks
        )
        if all_handler_tasks:
            try:
                self._logger.info(
                    f"Waiting for {len(all_handler_tasks)} handler tasks to complete..."
                )
                await asyncio.wait_for(
                    asyncio.gather(*all_handler_tasks, return_exceptions=True),
                    timeout=self._shutdown_timeout,
                )
                self._logger.info("All handlers completed successfully")
            except asyncio.TimeoutError:
                self._logger.warning(
                    f"Some handlers did not complete within {self._shutdown_timeout}s timeout"
                )
            except Exception as ex:
                self._logger.exception(
                    f"Error while waiting for handlers to complete: {ex}"
                )

        # Run shutdown handlers
        await self.run_shutdown_tasks()

        if isinstance(self._events_dispatcher, EventsDispatcher):
            await self._events_dispatcher.stop()
        self._events_dispatcher = None

        # Shutdown dispenser, which will try to send any queued outgoing messages first
        if self._dispenser_task:
            self._dispenser_task.cancel()
            await asyncio.gather(self._dispenser_task, return_exceptions=True)

    def setup(self):
        """
        Include the internal agent protocol, run startup tasks, and start background tasks.
        """
        self._logger.info(f"Starting agent with address: {self.address}")
        self.include(self._protocol)
        self.start_registration_loop()
        self.start_message_dispenser()
        self.start_message_receivers()
        self._loop.create_task(self.run_startup_tasks()).add_done_callback(
            lambda t: self.start_interval_tasks()
        )

    def start_registration_loop(self):
        """Start the registration loop."""
        if self._registration_policy:
            if self._endpoints:
                self._registration_task = self._loop.create_task(
                    self._schedule_registration()
                )
            else:
                self._logger.warning(
                    "No endpoints provided. Skipping registration: Agent won't be reachable."
                )

    def start_message_dispenser(self):
        """Start the message dispenser."""
        self._dispenser_task = self._loop.create_task(self._dispenser.run())

    async def run_startup_tasks(self):
        """Start startup tasks for the agent."""
        await self._update_agent_status(active=True)
        await self._resolve_events_enabled()
        if not self._events_enabled:
            self._events_dispatcher = None
        elif self._events_dispatcher is None:
            self._events_dispatcher = EventsDispatcher(
                self._identity, self._agentverse, logger=self._logger
            )
            await self._events_dispatcher.start()
        if self._events_enabled:
            await dispatch_events(
                self._identity,
                self._agentverse,
                AgentBatchEvents.from_message("Agent Started"),
                logger=self._logger,
            )
        for handler in self._on_startup:
            try:
                ctx = self._build_context()
                await handler(ctx)
            except OSError as ex:
                self._logger.exception(f"OS Error in startup handler: {ex}")
            except RuntimeError as ex:
                self._logger.exception(f"Runtime Error in startup handler: {ex}")
            except Exception as ex:
                self._logger.exception(f"Exception in startup handler: {ex}")

    def start_interval_tasks(self):
        """Start interval tasks for the agent."""
        for func, period in self._interval_handlers:
            if isinstance(period, Cron):
                delays = period.delays()
            else:
                delays = itertools.chain([0.0], itertools.repeat(period))
            task = self._loop.create_task(
                _run_interval(func, self._logger, self._build_context, delays)
            )
            self._interval_tasks.add(task)
            task.add_done_callback(self._interval_tasks.discard)

    def start_message_receivers(self):
        """Start message receiving tasks for the agent."""
        # start the background message queue processor
        self._message_queue_task = self._loop.create_task(self._process_message_queue())

    async def start_server(self):
        """Start the agent's server."""
        if self._enable_agent_inspector:
            inspector_url = f"{self._agentverse.url}/inspect/"
            escaped_uri = requests.utils.quote(f"http://127.0.0.1:{self._port}")  # type: ignore
            self._logger.info(
                f"Agent inspector available at {inspector_url}"
                f"?uri={escaped_uri}&address={self.address}"
            )
        await self._server.serve()

    async def run_async(self):
        """Create all tasks for the agent."""
        self.setup()

        coros = [self.start_server()]

        # remove server task if mailbox is enabled and no REST handlers are defined
        if self._use_mailbox and not self._rest_handlers:
            _ = coros.pop()
        if self._use_mailbox and self._mailbox_client is not None:
            coros.append(self._mailbox_client.run())

        # Convert coroutines to tasks
        tasks = [self._loop.create_task(coro) for coro in coros]

        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
        finally:
            self._logger.info("Shutting down agent...")
            try:
                await asyncio.wait_for(
                    self._shutdown(tasks), timeout=self._shutdown_timeout
                )
            except asyncio.TimeoutError:
                self._logger.warning(
                    f"Shutdown did not complete within {self._shutdown_timeout}s timeout"
                )
            except Exception as ex:
                self._logger.exception(f"Error during shutdown: {ex}")
            finally:
                # Cancel any remaining tasks
                remaining_tasks = [
                    t
                    for t in asyncio.all_tasks(self._loop)
                    if t is not asyncio.current_task(self._loop) and not t.done()
                ]
                if remaining_tasks:
                    for task in remaining_tasks:
                        task.cancel()
                    with contextlib.suppress(Exception):
                        await asyncio.gather(*remaining_tasks, return_exceptions=True)

            self._logger.info("Shutting down agent...complete.")

    def run(self):
        """
        Run the agent by itself.

        A fresh event loop is created for the agent and it is closed after the agent stops.
        """
        try:
            with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
                self._loop.run_until_complete(self.run_async())
        finally:
            if not self._loop.is_closed():
                self._loop.stop()
                self._loop.close()
            _clear_thread_loop_default(self._loop)

    def get_message_protocol(
        self, message_schema_digest
    ) -> tuple[str, Protocol] | None:
        """Get the protocol for a given message schema digest."""
        for protocol_digest, protocol in self.protocols.items():
            if message_schema_digest in protocol.models:
                return (protocol_digest, protocol)
        return None

    async def _handle_message(
        self,
        handler: MessageCallback,
        context: ExternalContext,
        sender: str,
        model_class: type[Model],
        message: Model,
    ):
        if self._events_enabled:
            self._report_message_received(context.session, sender)
        try:
            await handler(context, sender, message)
            context.validate_replies(model_class)
        except OSError as ex:
            self._logger.exception(f"OS Error in message handler: {ex}")
            self._report_handler_error(ex)
        except RuntimeError as ex:
            self._logger.exception(f"Runtime Error in message handler: {ex}")
            self._report_handler_error(ex)
        except Exception as ex:
            self._logger.exception(f"Exception in message handler: {ex}")
            self._report_handler_error(ex)

    async def _process_single_message(
        self,
        schema_digest: str,
        sender: str,
        message: JsonStr,
        session: uuid.UUID,
    ) -> None:
        """
        Process a single message from the queue.

        Args:
            schema_digest (str): The schema digest of the message.
            sender (str): The sender address.
            message (JsonStr): The message content.
            session (uuid.UUID): The session UUID.
        """
        # lookup the model definition
        model_class: type[Model] | None = self._models.get(schema_digest)
        if model_class is None:
            self._logger.warning(
                f"Received message with unrecognized schema digest: {schema_digest}"
            )
            return

        protocol_info = self.get_message_protocol(schema_digest)
        protocol_digest = protocol_info[0] if protocol_info else None

        if self._message_history:
            self._message_history.add_entry(
                EnvelopeHistoryEntry(
                    version=1,
                    sender=sender,
                    target=self.address,
                    session=session,
                    schema_digest=schema_digest,
                    protocol_digest=protocol_digest,
                    payload=message,
                )
            )

        context = ExternalContext(
            agent=AgentRepresentation(
                address=self.address,
                name=self._name,
                identity=self._identity,
                prefix=self._prefix,
            ),
            storage=self._storage,
            ledger=self._ledger,
            resolver=self._resolver,
            dispenser=self._dispenser,
            logger=self._logger,
            queries=self._queries,
            session=session,
            replies=self._replies,
            message_received=MsgInfo(
                message=message, sender=sender, schema_digest=schema_digest
            ),
            protocol=protocol_info,
            message_history=self._message_history,
            events_dispatcher=self._events_dispatcher,
        )

        # sanity check
        assert context.session == session, (
            "Context object should always have message session"
        )

        # parse the received message
        try:
            recovered = model_class.parse_raw(message)
        except ValidationError as ex:
            self._logger.warning(f"Unable to parse message: {ex}")
            await _send_error_message(
                context,
                sender,
                ErrorMessage(
                    error=f"Message does not conform to expected schema: {ex}"
                ),
            )
            return

        # attempt to find the handler
        handler: MessageCallback | None = self._unsigned_message_handlers.get(
            schema_digest
        )
        if handler is None:
            if not is_user_address(sender):
                handler = self._signed_message_handlers.get(schema_digest)
            elif schema_digest in self._signed_message_handlers:
                await _send_error_message(
                    context,
                    sender,
                    ErrorMessage(
                        error="Message must be sent from verified agent address"
                    ),
                )
                return

        if handler is not None:
            if self._handle_messages_concurrently:
                handler_task = asyncio.create_task(
                    self._handle_message(
                        handler=handler,
                        context=context,
                        sender=sender,
                        model_class=model_class,
                        message=recovered,
                    )
                )
                self._message_tasks.add(handler_task)
                handler_task.add_done_callback(self._message_tasks.discard)
            else:
                await self._handle_message(
                    handler=handler,
                    context=context,
                    sender=sender,
                    model_class=model_class,
                    message=recovered,
                )

    async def _process_message_queue(self):
        """Process the message queue."""
        try:
            while True:
                (
                    schema_digest,
                    sender,
                    message,
                    session,
                ) = await self._message_queue.get()
                try:
                    await self._process_single_message(
                        schema_digest, sender, message, session
                    )
                except Exception as ex:
                    self._logger.exception(f"Error processing message: {ex}")
        except (asyncio.CancelledError, KeyboardInterrupt):
            # Drain remaining messages from queue using get_nowait()
            while not self._message_queue.empty():
                try:
                    schema_digest, sender, message, session = (
                        self._message_queue.get_nowait()
                    )
                    await self._process_single_message(
                        schema_digest, sender, message, session
                    )
                except asyncio.QueueEmpty:
                    break
                except Exception as ex:
                    # Log error but continue draining to prevent message loss
                    self._logger.error(
                        f"Error processing message during shutdown: {ex}"
                    )


class Bureau:
    # pylint: disable=protected-access
    """
    A class representing a Bureau of agents.

    This class manages a collection of agents and orchestrates their execution.

    Attributes:
        _loop (asyncio.AbstractEventLoop): The event loop.
        _agents (list[Agent]): The list of agents to be managed by the bureau.
        _endpoints (list[dict[str, Any]]): The endpoint configuration for the bureau.
        _port (int): The port on which the bureau's server runs.
        _queries (dict[tuple[str, uuid.UUID], asyncio.Future]): dictionary mapping query
        (sender, session) pairs to their response Futures.
        _logger (Logger): The logger instance.
        _server (ASGIServer): The ASGI server instance for handling requests.
        _agentverse (AgentverseConfig): The agentverse configuration for the bureau.
        _use_mailbox (bool): A flag indicating whether mailbox functionality is enabled for any
        of the agents.
        _registration_policy (AgentRegistrationPolicy): The registration policy for the bureau.
    """

    def __init__(
        self,
        agents: list[Agent] | None = None,
        port: int | None = None,
        endpoint: str | list[str] | dict[str, dict] | None = None,
        agentverse: str | dict[str, str] | None = None,
        registration_policy: BatchRegistrationPolicy | None = None,
        ledger: LedgerClient | None = None,
        wallet: LocalWallet | None = None,
        seed: str | None = None,
        network: AgentNetwork = "testnet",
        loop: asyncio.AbstractEventLoop | None = None,
        log_level: int | str = logging.INFO,
        shutdown_timeout: int = 60,
        host: str = HOST,
        forwarded_allow_ips: str = FORWARDED_ALLOW_IPS,
    ):
        """
        Initialize a Bureau instance.

        Args:
            agents (list[Agent] | None): The list of agents to be managed by the bureau.
            port (int | None): The port number for the server.
            endpoint (str | list[str] | dict[str, dict] | None): The endpoint configuration.
            agentverse (str | dict[str, str] | None): The agentverse configuration.
            registration_policy (BatchRegistrationPolicy | None): The registration policy.
            ledger (LedgerClient | None): The ledger for the bureau.
            wallet (LocalWallet | None): The wallet for the bureau (overrides 'seed').
            seed (str | None): The seed phrase for the wallet (overridden by 'wallet').
            network (Literal["mainnet", "testnet"]): The network to use for the agent.
            loop (asyncio.AbstractEventLoop | None): The event loop.
            log_level (int | str): The logging level for the bureau.
            shutdown_timeout (int): The timeout for shutting down the bureau.
            host (str): The host address the bureau's server binds to. Defaults to
                all interfaces ("0.0.0.0"); use "127.0.0.1" to only accept local
                loopback connections.
            forwarded_allow_ips (str): Comma-separated list of proxy IP
                addresses whose X-Forwarded-For headers are trusted when deriving
                the client address. Defaults to the loopback addresses only
                ("127.0.0.1,::1"); this explicitly overrides uvicorn's
                FORWARDED_ALLOW_IPS environment variable. Set this only when
                the agent runs behind a trusted reverse proxy.
        """
        # See _default_event_loop: same Python 3.14+ loop resolution as Agent.
        self._loop = _default_event_loop(loop)
        self._agents: list[Agent] = []
        self._port = port or 8000
        self._host = host
        self._forwarded_allow_ips = forwarded_allow_ips
        self._queries: dict[tuple[str, uuid.UUID], asyncio.Future] = {}
        self._logger = get_logger("bureau", log_level)
        self._server = ASGIServer(
            port=self._port,
            loop=self._loop,
            queries=self._queries,
            logger=self._logger,
            host=self._host,
            forwarded_allow_ips=self._forwarded_allow_ips,
        )
        self._agentverse = parse_agentverse_config(agentverse)
        self._endpoints = parse_endpoint_config(
            endpoint, self._agentverse, False, False, self._logger
        )
        self._shutdown_timeout = shutdown_timeout
        self._use_mailbox = any(
            is_mailbox_agent(agent._endpoints, self._agentverse)
            for agent in self._agents
        )
        almanac_contract = get_almanac_contract(network)

        if wallet and seed:
            self._logger.warning(
                "Ignoring 'seed' argument because 'wallet' is provided."
            )
        elif seed:
            wallet = LocalWallet(
                PrivateKey(derive_key_from_seed(seed, LEDGER_PREFIX, 0)),
                prefix=LEDGER_PREFIX,
            )

        if registration_policy is not None:
            if (
                isinstance(registration_policy, BatchLedgerRegistrationPolicy)
                and wallet is None
            ):
                raise ValueError(
                    "Argument 'wallet' must be provided when using "
                    "the batch ledger registration policy."
                )
            self._registration_policy = registration_policy
        else:
            self._registration_policy = DefaultBatchRegistrationPolicy(
                ledger=ledger or get_ledger(network),
                wallet=wallet,
                almanac_contract=almanac_contract,
                testnet=network == "testnet",
                logger=self._logger,
                almanac_api=self._agentverse.almanac_api,
            )

        self._shared_events_dispatcher = SharedEventsDispatcher(
            self._agentverse, logger=self._logger
        )

        if agents is not None:
            for agent in agents:
                self.add(agent)

    def _update_agent(self, agent: Agent):
        """
        Update the agent to be taken over by the Bureau.

        Args:
            agent (Agent): The agent to be updated.
        """
        agent.update_loop(self._loop)
        agent.update_queries(self._queries)
        if is_mailbox_agent(agent._endpoints, self._agentverse):
            self._use_mailbox = True
        else:
            if agent._endpoints:
                self._logger.warning(
                    f"Overwriting the agent's endpoints {agent._endpoints} "
                    f"with the Bureau's endpoints {self._endpoints}."
                )
            agent.update_endpoints(self._endpoints)
        self._server._rest_handler_map.update(agent._server._rest_handler_map)

        # Run the batch Almanac API registration by default and only run the agent's
        # ledger registration if the Bureau is not using a batch ledger registration
        # policy because it has no wallet address.
        agent._registration_policy = None
        if (
            isinstance(self._registration_policy, DefaultBatchRegistrationPolicy)
            and self._registration_policy._ledger_policy is None
            and agent._almanac_contract is not None
        ):
            agent._registration_policy = LedgerBasedRegistrationPolicy(
                agent._ledger,
                agent._wallet,
                agent._almanac_contract,
                agent._network == "testnet",
                logger=agent._logger,
            )

        agent._agentverse = self._agentverse
        agent._logger.setLevel(self._logger.level)

        if agent._report_events:
            dispatcher = EventsDispatcher(agent._identity, self._agentverse)
            agent._events_dispatcher = self._shared_events_dispatcher.add_agent(
                dispatcher
            )

    def add(self, agent: Agent):
        """
        Add an agent to the bureau.

        Args:
            agent (Agent): The agent to be added.
        """
        if agent in self._agents:
            return
        self._update_agent(agent)
        self._agents.append(agent)

    async def _schedule_registration(self):
        """Start the batch registration loop."""
        if not any(agent._endpoints for agent in self._agents):
            return

        try:
            while True:
                time_to_next_registration = REGISTRATION_UPDATE_INTERVAL_SECONDS
                try:
                    await self._registration_policy.register()
                except InsufficientFundsError:
                    time_to_next_registration = 2 * AVERAGE_BLOCK_INTERVAL
                except Exception as ex:
                    if is_ledger_rpc_unavailable(ex):
                        self._logger.warning(
                            "Ledger network unavailable. Registration will retry later"
                        )
                        self._logger.debug(ex)
                    else:
                        self._logger.exception(f"Failed to register: {ex}")
                    time_to_next_registration = REGISTRATION_RETRY_INTERVAL_SECONDS

                await asyncio.sleep(time_to_next_registration)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            self._logger.info("Stopping registration loop.")

    async def _shutdown(self, tasks: list[asyncio.Task]):
        """Perform graceful bureau shutdown."""
        # Cancel server and mailbox tasks to stop receiving new messages
        main_tasks = [t for t in tasks if not t.done()]
        for task in main_tasks:
            task.cancel()
        await asyncio.gather(*main_tasks, return_exceptions=True)

        # Shutdown each agent
        for agent in self._agents:
            # If agent is running its own registration loop, stop it
            if agent._registration_task:
                agent._registration_task.cancel()
                await asyncio.gather(agent._registration_task, return_exceptions=True)

            # Set agent as inactive in Almanac if configured to do so
            if agent._mark_inactive_on_shutdown:
                try:
                    await agent._update_agent_status(active=False)
                except Exception as ex:
                    self._logger.exception(
                        f"Failed to update agent {agent.name} status to inactive: {ex}"
                    )

            # Cancel agent's message queue processor
            if agent._message_queue_task and not agent._message_queue_task.done():
                agent._message_queue_task.cancel()
                await asyncio.gather(agent._message_queue_task, return_exceptions=True)

            # Cancel agent's interval tasks
            for task in agent._interval_tasks:
                task.cancel()

            # Wait for agent's handlers to complete
            all_handler_tasks = list(
                agent._rest_tasks | agent._message_tasks | agent._interval_tasks
            )
            if all_handler_tasks:
                try:
                    self._logger.info(
                        f"Waiting for {len(all_handler_tasks)} handler "
                        f"tasks from agent {agent.name} to complete..."
                    )
                    await asyncio.wait_for(
                        asyncio.gather(*all_handler_tasks, return_exceptions=True),
                        timeout=agent._shutdown_timeout,
                    )
                    self._logger.info(
                        f"All handlers for agent {agent.name} completed successfully"
                    )
                except asyncio.TimeoutError:
                    self._logger.warning(
                        f"Some handlers for agent {agent.name} did not complete within timeout"
                    )
                except Exception as ex:
                    self._logger.exception(
                        f"Error while waiting for agent {agent.name} handlers: {ex}"
                    )

            # Run agent's shutdown handlers
            await agent.run_shutdown_tasks()

            # Shutdown agent's dispenser
            if agent._dispenser_task:
                agent._dispenser_task.cancel()
                await asyncio.gather(agent._dispenser_task, return_exceptions=True)

        self._shared_events_dispatcher.stop()
        with contextlib.suppress(TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(
                self._events_dispatcher_task,
                timeout=self._shutdown_timeout,
            )

    async def run_async(self):
        """Run the agents managed by the bureau."""
        coros = [self._server.serve()]
        if not self._agents:
            self._logger.warning("No agents to run.")
            return
        for agent in self._agents:
            agent.setup()
            self._registration_policy.add_agent(agent.info, agent._identity)
            if (
                is_mailbox_agent(agent._endpoints, self._agentverse)
                and agent.mailbox_client is not None
            ):
                coros.append(agent.mailbox_client.run())

        self._events_dispatcher_task = self._loop.create_task(
            self._shared_events_dispatcher.run()
        )
        self._loop.create_task(self._schedule_registration())

        # Convert coroutines to tasks
        tasks = [self._loop.create_task(coro) for coro in coros]

        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        except (asyncio.CancelledError, KeyboardInterrupt):
            pass
        finally:
            self._logger.info("Shutting down bureau...")
            try:
                await asyncio.wait_for(
                    self._shutdown(tasks), timeout=self._shutdown_timeout
                )
            except asyncio.TimeoutError:
                self._logger.warning("Bureau shutdown did not complete within timeout")
            except Exception as ex:
                self._logger.exception(f"Error during bureau shutdown: {ex}")
            finally:
                # Cancel any remaining tasks (check if loop is open to avoid errors on force quit)
                if not self._loop.is_closed():
                    remaining_tasks = [
                        t
                        for t in asyncio.all_tasks(self._loop)
                        if t is not asyncio.current_task(self._loop) and not t.done()
                    ]
                    if remaining_tasks:
                        for task in remaining_tasks:
                            task.cancel()
                        with contextlib.suppress(Exception):
                            await asyncio.gather(
                                *remaining_tasks, return_exceptions=True
                            )

            self._logger.info("Shutting down bureau...complete.")

    def run(self):
        """Run the bureau."""
        try:
            with contextlib.suppress(asyncio.CancelledError, KeyboardInterrupt):
                self._loop.run_until_complete(self.run_async())
        finally:
            if not self._loop.is_closed():
                self._loop.stop()
                self._loop.close()
            _clear_thread_loop_default(self._loop)
