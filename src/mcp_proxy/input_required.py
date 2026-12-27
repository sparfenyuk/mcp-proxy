"""Ask 2026-07-28 clients for input while a proxied tool call keeps running.

A proxied server that asks a question mid-call sends `elicitation/create` and waits. A
2026-07-28 client cannot receive that request: its server has to answer the tool call
with an `InputRequiredResult`, and the client sends the same call again with the answer.

The tool must not run twice, so its call outlives the HTTP request that started it. It
stays here while the user decides, and the retry picks it up again by `requestState`.
"""

import contextlib
import itertools
import math
import secrets
import typing as t
from dataclasses import dataclass, field

import anyio
import anyio.abc
from mcp import types
from mcp.server import ServerRequestContext
from mcp.shared.dispatcher import ProgressFnT
from mcp.shared.exceptions import MCPError

# How long a call may stay unclaimed after its question has timed out. The proxied server
# gets that time to finish without an answer, and a late client to collect the result.
_UNCLAIMED_GRACE: t.Final[float] = 60

AskClient = t.Callable[[types.ElicitRequestParams], t.Awaitable[types.ElicitResult]]
ListTools = t.Callable[
    [ServerRequestContext[t.Any], types.PaginatedRequestParams | None],
    t.Awaitable[types.ListToolsResult],
]
RunTool = t.Callable[[AskClient, ProgressFnT | None], t.Awaitable[types.CallToolResult]]


@dataclass
class _Question:
    params: types.ElicitRequestParams
    answered: anyio.Event = field(default_factory=anyio.Event)
    answer: types.ElicitResult | None = None


@dataclass
class _Call:
    """One running tool call and the client request that currently waits for it."""

    name: str
    arguments: dict[str, t.Any] | None
    ctx: ServerRequestContext[t.Any]
    progress: ProgressFnT | None
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    questions: dict[str, _Question] = field(default_factory=dict)
    question_ids: t.Iterator[int] = field(default_factory=lambda: itertools.count(1))
    token: str = ""
    outcome: types.CallToolResult | Exception | None = None
    collected: anyio.Event = field(default_factory=anyio.Event)
    changed: anyio.Event = field(default_factory=anyio.Event)

    def notify(self) -> None:
        """Wake the client request that waits for a question or the outcome."""
        self.changed.set()
        self.changed = anyio.Event()

    async def ask(self, params: types.ElicitRequestParams) -> types.ElicitResult:
        """Hand one question to the client and wait for the retry that answers it."""
        mode = types.ElicitationCapability.model_validate({params.mode: {}})
        if not self.ctx.session.check_client_capability(types.ClientCapabilities(elicitation=mode)):
            message = f"the client did not declare {params.mode} elicitation"
            raise MCPError(types.INVALID_REQUEST, message)
        key = f"elicitation-{next(self.question_ids)}"
        question = self.questions[key] = _Question(params)
        self.notify()
        try:
            await question.answered.wait()
        finally:
            self.questions.pop(key, None)
        assert question.answer is not None  # noqa: S101
        return question.answer

    def answer(self, responses: types.InputResponses | None) -> None:
        """Pass on the answers to open questions and ignore everything else."""
        for key, response in (responses or {}).items():
            if key in self.questions and isinstance(response, types.ElicitResult):
                question = self.questions.pop(key)
                question.answer = response
                question.answered.set()

    async def forward_progress(
        self, progress: float, total: float | None, message: str | None
    ) -> None:
        """Report progress to the client request that currently waits for this call."""
        if self.progress is not None:
            await self.progress(progress, total, message)


class PausableCalls:
    """The tool calls of one proxied server that can stop and ask a 2026-07-28 client."""

    def __init__(self, tasks: anyio.abc.TaskGroup, answer_timeout: float) -> None:
        """Run calls in `tasks`, and drop one that nobody returns to after `answer_timeout`."""
        self._tasks = tasks
        self._unclaimed_timeout = answer_timeout + _UNCLAIMED_GRACE
        self._paused: dict[str, _Call] = {}
        self._listed: dict[str | None, types.ListToolsResult] = {}

    async def handle(
        self,
        ctx: ServerRequestContext[t.Any],
        params: types.CallToolRequestParams,
        run: RunTool,
        progress: ProgressFnT | None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        """Start a tool call, or continue the one that `params.request_state` names."""
        if params.request_state is None:
            call = _Call(params.name, params.arguments, ctx, progress)
            self._tasks.start_soon(self._run, call, run)
        else:
            call = self._claim(params)
            call.ctx = ctx
            call.progress = progress
            call.answer(params.input_responses)
        try:
            while call.outcome is None and not call.questions:
                await call.changed.wait()
        except anyio.get_cancelled_exc_class():
            call.scope.cancel()
            raise
        if call.outcome is None:
            return self._pause(call)
        call.collected.set()
        if isinstance(call.outcome, Exception):
            raise call.outcome
        return call.outcome

    async def list_tools(
        self,
        ctx: ServerRequestContext[t.Any],
        params: types.PaginatedRequestParams | None,
        forward: ListTools,
    ) -> types.ListToolsResult:
        """List tools, from memory when that is only needed to check a retry.

        The SDK looks up the tool's schema to check the headers of a `tools/call`. A
        proxied server that handles one message at a time cannot answer that before it has
        the reply to its question, which is in the very request being checked.
        """
        cursor = params.cursor if params else None
        checks_a_call = ctx.request and ctx.request.headers.get("mcp-method") == "tools/call"
        if self._paused and checks_a_call and cursor in self._listed:
            return self._listed[cursor]
        result = await forward(ctx, params)
        if cursor is None and result.next_cursor not in self._listed:
            self._listed.clear()  # the remembered pages belong to an older list
        self._listed[cursor] = result
        return result

    async def _run(self, call: _Call, run: RunTool) -> None:
        """Run the tool and keep the outcome until a client request collects it."""
        progress = call.forward_progress if call.progress is not None else None
        try:
            with call.scope:
                try:
                    call.outcome = await run(call.ask, progress)
                except Exception as exc:  # noqa: BLE001
                    call.outcome = exc  # raised again in the client request that collects it
                call.notify()
                await call.collected.wait()
        finally:
            self._paused.pop(call.token, None)
            if call.outcome is None:
                call.outcome = MCPError(types.INTERNAL_ERROR, "Tool call cancelled")
                call.notify()

    def _pause(self, call: _Call) -> types.InputRequiredResult:
        # The token is the only way back to the call: random, single use and short-lived.
        call.token = secrets.token_urlsafe(32)
        self._paused[call.token] = call
        call.scope.deadline = anyio.current_time() + self._unclaimed_timeout
        return types.InputRequiredResult(
            input_requests={
                key: types.ElicitRequest(params=question.params)
                for key, question in call.questions.items()
            },
            request_state=call.token,
        )

    def _claim(self, params: types.CallToolRequestParams) -> _Call:
        call = self._paused.get(params.request_state or "")
        if (
            call is None
            or call.scope.cancel_called
            or (call.name, call.arguments) != (params.name, params.arguments)
        ):
            raise MCPError(types.INVALID_PARAMS, "Invalid or expired requestState")
        del self._paused[call.token]
        call.scope.deadline = math.inf
        return call


@contextlib.asynccontextmanager
async def pausable_calls(answer_timeout: float) -> t.AsyncIterator[PausableCalls]:
    """Keep paused calls for as long as the proxy serves, and cancel them when it stops."""
    async with anyio.create_task_group() as tasks:
        yield PausableCalls(tasks, answer_timeout)
        tasks.cancel_scope.cancel()
