

# src.uagents.asgi



#### ALL_NETWORKS

any client



#### DOCKER_NETWORKS

default docker bridge networks



## RequestBodyTooLargeError Objects[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L99)

```python
class RequestBodyTooLargeError(Exception)
```

Raised when an incoming request body exceeds the maximum allowed size.



## ASGIServer Objects[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L128)

```python
class ASGIServer()
```

ASGI server for receiving incoming envelopes.



#### __init__[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L131)
```python
def __init__(port: int,
             loop: asyncio.AbstractEventLoop,
             queries: dict[tuple[str, UUID], asyncio.Future],
             logger: Logger | None = None,
             max_body_size: int | None = None,
             host: str = HOST,
             forwarded_allow_ips: str = FORWARDED_ALLOW_IPS)
```

Initialize the ASGI server.

**Arguments**:

- `port` _int_ - The port to listen on.
- `loop` _asyncio.AbstractEventLoop_ - The event loop to use.
- `queries` _dict[tuple[str, UUID], asyncio.Future]_ - The dictionary of pending
  sync queries to resolve, keyed by (sender, session).
- `logger` _Logger | None_ - The logger to use.
- `max_body_size` _int | None_ - The maximum size of an incoming request body
  in bytes; larger requests are rejected with a 413 response. If None,
  DEFAULT_MAX_BODY_SIZE_BYTES is used.
- `host` _str_ - The host address to bind the server to. Defaults to all
  interfaces ("0.0.0.0"); use "127.0.0.1" to only accept local
  loopback connections.
- `forwarded_allow_ips` _str_ - Comma-separated list of proxy IP
  addresses whose X-Forwarded-For headers are trusted when deriving
  the client address. Defaults to the loopback addresses only
  ("127.0.0.1,::1"); this explicitly overrides uvicorn's
  FORWARDED_ALLOW_IPS environment variable. Set this only when
  the agent runs behind a trusted reverse proxy.



#### server[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L177)
```python
@property
def server() -> uvicorn.Server | None
```

Property to access the underlying uvicorn server.



#### add_rest_endpoint[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L182)
```python
def add_rest_endpoint(address: str,
                      method: RestMethod,
                      endpoint: str,
                      request: type[Model] | None,
                      response: type[Model | BaseModel],
                      allowed_networks: list[str] | None = None)
```

Add a REST endpoint to the server.

**Arguments**:

- `address` _str_ - The address of the agent handling the endpoint.
- `method` _RestMethod_ - The HTTP method of the endpoint.
- `endpoint` _str_ - The path of the endpoint.
- `request` _type[Model] | None_ - The request model of the endpoint.
- `response` _type[Model | BaseModel]_ - The response model of the endpoint.
- `allowed_networks` _list[str] | None_ - Additional networks (in CIDR
  notation or as single IP addresses) whose clients may access the
  endpoint, on top of loopback clients, which are always allowed.
  Defaults to None, meaning only local clients can reach it.



#### has_rest_endpoint[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L212)
```python
def has_rest_endpoint(method: RestMethod, endpoint: str) -> bool
```

Check if the server has a REST endpoint registered.



#### handle_readiness_probe[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L261)
```python
async def handle_readiness_probe(headers: CaseInsensitiveDict, send)
```

Handle a readiness probe sent via the HEAD method.



#### handle_missing_content_type[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L287)
```python
async def handle_missing_content_type(headers: CaseInsensitiveDict, send)
```

Handle missing content type header.



#### serve[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L299)
```python
async def serve()
```

Start the server.



#### __call__[↗](https://github.com/fetchai/uAgents/blob/main/python/src/uagents/asgi.py#L421)
```python
async def __call__(scope, receive, send)
```

Handle an incoming ASGI message, dispatching the envelope to the appropriate handler,
and waiting for any queries to be resolved.

