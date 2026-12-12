"""NotebookLM MCP server."""

import argparse
import asyncio
import json
import logging
from collections.abc import Iterable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, assert_never, override

from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.caching import CacheHint
from mcp.server.connection import MODERN_PROTOCOL_VERSIONS
from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS, GetPromptResult, InputRequiredResult, ToolAnnotations
from pydantic import AnyUrl, Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
lazy from notebooklm import NotebookLMClient
lazy from notebooklm.rpc import AudioFormat, AudioLength

type SourceType = Literal["url", "text", "youtube", "file"]
type ArtifactType = Literal["audio", "video", "report"]
# Mirrors the CLI's kebab-case choices (src/notebooklm/cli/generate_cmd.py) so
# tool callers and CLI users describe audio style the same way.
type AudioFormatChoice = Literal["deep-dive", "brief", "critique", "debate"]
type AudioLengthChoice = Literal["short", "default", "long"]

# Values are AudioFormat/AudioLength member names, resolved at the call site
# so importing the server does not load notebooklm (lazy import).
_AUDIO_FORMAT_MEMBERS: frozendict[AudioFormatChoice, str] = frozendict(
    {  # pyright: ignore[reportCallIssue]  # typeshed frozendict stub has no __new__
        "deep-dive": "DEEP_DIVE",
        "brief": "BRIEF",
        "critique": "CRITIQUE",
        "debate": "DEBATE",
    }
)
_AUDIO_LENGTH_MEMBERS: frozendict[AudioLengthChoice, str] = frozendict(
    {  # pyright: ignore[reportCallIssue]  # typeshed frozendict stub has no __new__
        "short": "SHORT",
        "default": "DEFAULT",
        "long": "LONG",
    }
)

# Tool annotations let clients (claude.ai) auto-approve safe calls and warn on
# writes. Every tool talks to Google, so all are open-world.
_READ = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)
_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)

# Plain alias (not `type`): pydantic inlines it, so no $ref in the tool schema.
NotebookId = Annotated[
    str, Field(description="Notebook id from list_notebooks or create_notebook.")
]


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

SERVER_NAME = "notebooklm"
SERVER_WEBSITE_URL = "https://github.com/teng-lin/notebooklm-py"
SERVER_INSTRUCTIONS = """Google NotebookLM MCP Server

Drives Google NotebookLM: notebooks, sources, grounded Q&A and studio artifacts.

Typical flow:
1. list_notebooks (or create_notebook) to get a notebook_id.
2. add_source to load material; new sources take a moment to process, so
   check list_sources status before relying on them.
3. ask_question for answers cited against the notebook's sources.
4. generate_artifact starts audio/video/report generation and returns a
   task_id at once; generation takes minutes. Poll get_artifact_status every
   30-60 s until status is completed (url is then set) or failed.

Remote deployments use Streamable HTTP and accept only bearer tokens issued
by the configured OIDC provider. The server itself uses your existing local
NotebookLM login state.
"""


class NotebookLMClientManager:
    """Lazy lifecycle management for the shared NotebookLM client."""

    def __init__(self) -> None:
        self._client: NotebookLMClient | None = None
        self._lock: asyncio.Lock = asyncio.Lock()

    async def get_client(self) -> NotebookLMClient:
        async with self._lock:
            if self._client is None:
                client = await NotebookLMClient.from_storage()
                self._client = await client.__aenter__()
            return self._client

    async def close(self) -> None:
        async with self._lock:
            if self._client is not None:
                await self._client.__aexit__(None, None, None)
                self._client = None


def _serialize_notebook(notebook: Any) -> dict[str, Any]:
    return {
        "id": notebook.id,
        "title": notebook.title,
        "created_at": notebook.created_at.isoformat() if notebook.created_at else None,
        "is_owner": notebook.is_owner,
        "sources_count": getattr(notebook, "sources_count", None),
    }


def _serialize_source(source: Any) -> dict[str, Any]:
    return {
        "id": source.id,
        "title": source.title,
        "url": source.url,
        "kind": source.kind.value,
        "status": source.status,
        "created_at": source.created_at.isoformat() if source.created_at else None,
    }


def _serialize_reference(reference: Any) -> dict[str, Any]:
    return {
        "source_id": reference.source_id,
        "citation_number": reference.citation_number,
        "cited_text": reference.cited_text,
        "start_char": reference.start_char,
        "end_char": reference.end_char,
        "chunk_id": reference.chunk_id,
    }


def _serialize_generation_status(status: Any, artifact_type: str | None = None) -> dict[str, Any]:
    payload = {
        "task_id": status.task_id,
        "artifact_id": status.task_id,
        "status": status.status,
        "url": status.url,
        "error": status.error,
        "error_code": status.error_code,
        "metadata": status.metadata,
    }
    if artifact_type is not None:
        payload["artifact_type"] = artifact_type
    return payload


async def _add_source_for_type(
    client: NotebookLMClient,
    *,
    notebook_id: str,
    source_type: SourceType,
    content: str,
    title: str | None,
) -> Any:
    """Dispatch source creation to the correct NotebookLM client method."""

    match source_type:
        case "url" | "youtube":
            # notebooklm-py auto-detects YouTube URLs via add_url()
            return await client.sources.add_url(notebook_id, content)
        case "text":
            return await client.sources.add_text(notebook_id, title or "Text source", content)
        case "file":
            return await client.sources.add_file(notebook_id, Path(content).expanduser())
        case _:
            assert_never(source_type)


def _json(payload: object) -> str:
    """Compact JSON, byte-identical to starlette's JSONResponse body."""
    return json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


async def _notebook_with_sources(client: NotebookLMClient, notebook_id: str) -> dict[str, Any]:
    notebook, sources = await asyncio.gather(
        client.notebooks.get(notebook_id),
        client.sources.list(notebook_id),
    )
    return _serialize_notebook(notebook) | {"sources": [_serialize_source(s) for s in sources]}


# "Resource not found" in the 2025-11-25 era. The 2026-07-28 era moved it to
# -32602 (INVALID_PARAMS); mcp 2.x sends -32602 in both eras, so legacy
# clients get -32002 from NotebookLMServer.read_resource below.
RESOURCE_NOT_FOUND = -32002

# 2026-07-28 freshness hints. The tool, prompt and resource lists are code
# constants, identical for every caller and changed only by a deploy, so a
# client may reuse them for 5 minutes. "private" because every remote request is
# OAuth-scoped: a shared cache must not serve one principal's result to another.
# resources/read has no hint (SDK default: 0 ms, private) because both resources
# are live NotebookLM data.
LIST_CACHE_HINT = CacheHint(ttl_ms=300_000, scope="private")
CACHE_HINTS = frozendict(
    {  # pyright: ignore[reportCallIssue]  # typeshed frozendict stub has no __new__
        "server/discover": LIST_CACHE_HINT,
        "tools/list": LIST_CACHE_HINT,
        "prompts/list": LIST_CACHE_HINT,
        "resources/list": LIST_CACHE_HINT,
        "resources/templates/list": LIST_CACHE_HINT,
    }
)

ALLOWED_HOSTS = ["127.0.0.1:*", "localhost:*", "[::1]:*", "notebook.jovanovic.org.uk"]
# DNS-rebinding protection treats an *unset* allowed_origins as "reject every
# request that carries an Origin header" (see
# mcp.server.transport_security._validate_origin) rather than "no restriction"
# — only requests with no Origin header at all (same-origin navigations, curl,
# most non-browser MCP clients) pass through un-checked. Browser-based MCP
# clients (the claude.ai connector UI) always send Origin on cross-origin POSTs,
# so without this the OAuth dance can complete and still have every real /mcp
# call rejected with 403 "Invalid Origin header" — a token being valid never
# matters if this check fires first.
ALLOWED_ORIGINS = [
    "https://claude.ai",
    "https://notebook.jovanovic.org.uk",
    "http://localhost:*",
    "http://127.0.0.1:*",
]


class NotebookLMServer(MCPServer):
    """MCPServer with this deployment's transport security and not-found codes.

    mcp 2.x takes transport security per HTTP app rather than in the
    constructor, so streamable_http_app() fills it in here: every caller
    (remote.py, tests, `run`) gets the same host and origin allow-lists.

    Unknown resources and prompts are rejected before any function runs. The
    checks only match URIs and names against what is registered; they never
    call a resource function (the notebook template calls Google).
    """

    def __init__(self, *args: Any, host: str = "127.0.0.1", **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._http_host: str = host
        self._transport_security: TransportSecuritySettings = TransportSecuritySettings(
            allowed_hosts=ALLOWED_HOSTS, allowed_origins=ALLOWED_ORIGINS
        )

    @override
    def streamable_http_app(self, **kwargs: Any) -> Starlette:
        # run_streamable_http_async passes transport_security=None explicitly,
        # so replace None rather than only filling a missing key.
        if kwargs.get("transport_security") is None:
            kwargs["transport_security"] = self._transport_security
        kwargs.setdefault("host", self._http_host)
        return super().streamable_http_app(**kwargs)

    @override
    async def read_resource(
        self, uri: AnyUrl | str, context: Context[Any, Any] | None = None
    ) -> Iterable[ReadResourceContents] | InputRequiredResult:
        uri_str = str(uri)
        manager = self._resource_manager
        known = any(str(r.uri) == uri_str for r in manager.list_resources()) or any(
            t.matches(uri_str) is not None for t in manager.list_templates()
        )
        if not known:
            modern = context is not None and context.protocol_version in MODERN_PROTOCOL_VERSIONS
            raise MCPError(
                code=INVALID_PARAMS if modern else RESOURCE_NOT_FOUND,
                message=f"Resource not found: {uri_str}",
                data={"uri": uri_str},
            )
        return await super().read_resource(uri, context)

    @override
    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        context: Context[Any, Any] | None = None,
    ) -> GetPromptResult | InputRequiredResult:
        if self._prompt_manager.get_prompt(name) is None:
            raise MCPError(code=INVALID_PARAMS, message=f"Unknown prompt: {name}")
        return await super().get_prompt(name, arguments, context)


# fp: ok[FP005] registration shell: its length is the nested tool definitions
def create_mcp_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8006,
    auth_settings: AuthSettings | None = None,
    token_verifier: TokenVerifier | None = None,
) -> NotebookLMServer:
    """Create the MCP server for stdio or remote HTTP transports.

    `port` is only used by `main` when running Streamable HTTP directly.
    """

    client_manager = NotebookLMClientManager()

    @asynccontextmanager
    async def lifespan(_: MCPServer[Any]):
        try:
            yield
        finally:
            await client_manager.close()

    mcp = NotebookLMServer(
        name=SERVER_NAME,
        instructions=SERVER_INSTRUCTIONS,
        website_url=SERVER_WEBSITE_URL,
        host=host,
        auth=auth_settings,
        token_verifier=token_verifier,
        lifespan=lifespan,
        cache_hints=CACHE_HINTS,
    )

    @mcp.custom_route("/health", methods=["GET"], include_in_schema=False)
    async def health_check(_: Request):
        return JSONResponse({"status": "ok", "server": SERVER_NAME})

    @mcp.custom_route("/healthz", methods=["GET"], include_in_schema=False)
    async def healthz(_: Request):
        return JSONResponse({"status": "ok", "server": SERVER_NAME})

    @mcp.custom_route("/", methods=["GET"], include_in_schema=False)
    async def root(_: Request):
        return JSONResponse(
            {
                "name": SERVER_NAME,
                "transport": "streamable-http",
                "oauth_enabled": auth_settings is not None,
                "endpoints": {
                    "mcp": "/mcp",
                    "health": "/health",
                    "resource_metadata": "/.well-known/oauth-protected-resource/mcp"
                    if auth_settings
                    else None,
                },
            }
        )

    async def _client() -> NotebookLMClient:
        return await client_manager.get_client()

    @mcp.tool(annotations=_READ)
    async def list_notebooks() -> list[dict[str, Any]]:
        """List all notebooks in the NotebookLM account, with ids and source counts."""

        notebooks = await (await _client()).notebooks.list()
        return [_serialize_notebook(notebook) for notebook in notebooks]

    @mcp.tool(annotations=_WRITE)
    async def create_notebook(title: str) -> dict[str, Any]:
        """Create a new, empty NotebookLM notebook and return it (including its id)."""

        return _serialize_notebook(await (await _client()).notebooks.create(title))

    @mcp.tool(annotations=_READ)
    async def get_notebook(notebook_id: NotebookId) -> dict[str, Any]:
        """Get notebook metadata plus its current sources."""

        return await _notebook_with_sources(await _client(), notebook_id)

    @mcp.tool(annotations=_READ)
    async def list_sources(notebook_id: NotebookId) -> list[dict[str, Any]]:
        """List a notebook's sources with their processing status."""

        sources = await (await _client()).sources.list(notebook_id)
        return [_serialize_source(source) for source in sources]

    @mcp.tool(annotations=_WRITE)
    async def add_source(
        notebook_id: NotebookId,
        source_type: SourceType,
        content: Annotated[
            str,
            Field(
                description="A URL (url/youtube), the text itself (text), or a path "
                "on the server's filesystem (file)."
            ),
        ],
        title: Annotated[str | None, Field(description="Title for text sources.")] = None,
    ) -> dict[str, Any]:
        """Add a source to a notebook. Sources process asynchronously after adding."""

        source = await _add_source_for_type(
            await _client(),
            notebook_id=notebook_id,
            source_type=source_type,
            content=content,
            title=title,
        )
        return _serialize_source(source)

    @mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
    async def ask_question(notebook_id: NotebookId, question: str) -> dict[str, Any]:
        """Ask NotebookLM a question answered only from the notebook's sources.

        The answer carries numbered citations; references map each number to
        the source_id and the cited text.
        """

        result = await (await _client()).chat.ask(notebook_id, question)
        return {
            "answer": result.answer,
            "conversation_id": result.conversation_id,
            "turn_number": result.turn_number,
            "is_follow_up": result.is_follow_up,
            "references": [_serialize_reference(reference) for reference in result.references],
        }

    @mcp.tool(annotations=_WRITE)
    async def generate_artifact(
        notebook_id: NotebookId,
        artifact_type: ArtifactType,
        instructions: Annotated[
            str | None,
            Field(
                description='Free-text customization, e.g. "casual, energetic two-host '
                'banter debating the differentials, like an EM case review".'
            ),
        ] = None,
        audio_format: Annotated[AudioFormatChoice | None, Field(description="Audio only.")] = None,
        audio_length: Annotated[AudioLengthChoice | None, Field(description="Audio only.")] = None,
    ) -> dict[str, Any]:
        """Start generating an audio, video or report artifact; returns a task_id at once.

        Generation takes minutes: poll get_artifact_status with the task_id.
        """

        client = await _client()
        match artifact_type:
            case "audio":
                status = await client.artifacts.generate_audio(
                    notebook_id,
                    instructions=instructions,
                    audio_format=AudioFormat[_AUDIO_FORMAT_MEMBERS[audio_format]]
                    if audio_format
                    else None,
                    audio_length=AudioLength[_AUDIO_LENGTH_MEMBERS[audio_length]]
                    if audio_length
                    else None,
                )
            case "video":
                status = await client.artifacts.generate_video(
                    notebook_id, instructions=instructions
                )
            case "report":
                status = await client.artifacts.generate_report(
                    notebook_id, custom_prompt=instructions
                )
            case _:
                assert_never(artifact_type)
        return _serialize_generation_status(status, artifact_type=artifact_type)

    @mcp.tool(annotations=_READ)
    async def get_artifact_status(
        notebook_id: NotebookId,
        task_id: Annotated[str, Field(description="task_id returned by generate_artifact.")],
    ) -> dict[str, Any]:
        """Check an artifact generation task: in progress, completed (with url) or failed."""

        status = await (await _client()).artifacts.poll_status(notebook_id, task_id)
        return _serialize_generation_status(status)

    @mcp.resource("notebooklm://notebooks")
    async def notebooks_resource() -> str:
        """Machine-readable JSON dump of all notebooks."""

        notebooks = await (await _client()).notebooks.list()
        return _json([_serialize_notebook(n) for n in notebooks])

    @mcp.resource("notebooklm://notebooks/{notebook_id}")
    async def notebook_resource(notebook_id: str) -> str:
        """Machine-readable JSON dump of one notebook and its sources."""

        payload = await _notebook_with_sources(await _client(), notebook_id)
        return _json(payload)

    return mcp


def main() -> None:
    """Run the MCP server with stdio by default."""

    parser = argparse.ArgumentParser(description="NotebookLM MCP server")
    _ = parser.add_argument(
        "transport",
        nargs="?",
        default="stdio",
        choices=["stdio", "streamable-http"],
        help="Transport to run. HTTP+SSE was removed; use 'streamable-http'.",
    )
    _ = parser.add_argument("--host", default="127.0.0.1")
    _ = parser.add_argument("--port", type=int, default=8006)
    args = parser.parse_args()

    mcp = create_mcp_server(host=args.host, port=args.port)
    if args.transport == "stdio":
        mcp.run("stdio")
    else:
        mcp.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
