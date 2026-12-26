"""Sub-agent definitions: Pedagogy, Learning Experience, Product Manager, and Coding DeepAgents.

Planning sub-agents (Pedagogy, LX, PM) use a deterministic sequential tool-handoff
middleware (`make_tool_handoff_middleware`) so the model only sees the single valid
tool for its current step rather than all filesystem tools at once.
"""

import os

from deepagents import create_deep_agent
from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    LocalShellBackend,
    StateBackend,
)
from deepagents.backends.langsmith import LangSmithSandbox
from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelRequest,
    ModelResponse,
    TodoListMiddleware,
    wrap_model_call,
)
from langchain.agents.structured_output import ToolStrategy
from langchain.tools import tool
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith.sandbox import SandboxClient

from .langtools import TOOLS, SubAgentSummary
from .models import (
    BASE_DIR,
    coder_llm,
    planner_llm,
    prompts,
    retry_tool_use_failed,
)


# ---------------------------------------------------------------------------
# 1. Sequential Tool-Handoff Middleware for Planning Sub-Agents
# ---------------------------------------------------------------------------
def make_tool_handoff_middleware(*, requires_read: bool):
    """Create a middleware that enforces deterministic, step-by-step tool handoffs.

    At each model call within the current user turn, completed `ToolMessage` outputs
    are inspected and `request.tools` / `request.response_format` are narrowed so
    only the current step's tool is bound:

    - `NEW_ARTIFACT` mode:
        * `requires_read=False` (Pedagogy): `create_file` -> `SubAgentSummary`
        * `requires_read=True`  (LX, PM):   `read_file` -> `create_file` -> `SubAgentSummary`
    - `REVISION` mode (all planning sub-agents):
        * `read_file` -> `edit_file` -> `SubAgentSummary`

    Step advancement rules:
    - A step only advances when its tool output does not start with `"Error:"`,
      allowing the model to retry (e.g., setting `overwrite=True`) if a call fails.
    - `SubAgentSummary` (`response_format`) is hidden during `read_file` and
      `create_file` / `edit_file` steps so the agent cannot exit prematurely.
    - Fail-safe: after 3 tool errors in the same turn, `SubAgentSummary` is unlocked
      so the agent can terminate cleanly with `status="FAILED"` instead of looping.

    Args:
        requires_read: Whether `NEW_ARTIFACT` mode must read an upstream artifact
            via `read_file` before writing its deliverable (`True` for LX and PM,
            `False` for Pedagogy).
    """

    @wrap_model_call
    def sequential_tool_handoff(request: ModelRequest, handler) -> ModelResponse:
        # Isolate messages from the latest HumanMessage onward so prior checkpointed
        # turns on the same thread_id do not affect the current turn's step state.
        last_human_idx = -1
        latest_user_text = ""
        for idx, msg in enumerate(request.messages):
            if isinstance(msg, HumanMessage):
                last_human_idx = idx
                latest_user_text = str(msg.content)

        turn_messages = (
            request.messages[last_human_idx + 1 :]
            if last_human_idx >= 0
            else request.messages
        )
        tool_messages = [m for m in turn_messages if isinstance(m, ToolMessage)]

        def _is_tool_error(msg: ToolMessage) -> bool:
            """Detect both `langtools.py` ('Error: ...') and LangGraph ToolNode ('Error executing...') failures."""
            if getattr(msg, "status", None) == "error":
                return True
            text = str(msg.content).lstrip()
            if text.startswith(("Error:", "Error ")):
                return True
            # Treat a completely empty read_file payload as unusable upstream input
            if msg.name == "read_file" and not text:
                return True
            return False

        # Track tools that completed without any error
        completed_tools = {
            m.name for m in tool_messages if not _is_tool_error(m)
        }
        read_errors = sum(
            1 for m in tool_messages if m.name == "read_file" and _is_tool_error(m)
        )
        write_errors = sum(
            1
            for m in tool_messages
            if m.name in {"create_file", "edit_file"} and _is_tool_error(m)
        )

        # Fail-safe exit: if read_file or write tool failed twice in this turn,
        # unlock SubAgentSummary so the agent can report NEEDS_CLARIFICATION/FAILED cleanly.
        if read_errors >= 2 or write_errors >= 2:
            print("[Tool Handoff] Tool error threshold reached -> handing off to SubAgentSummary")
            return handler(request.override(tools=[], tool_choice="any"))

        # Select sequence based on MODE (REVISION vs NEW_ARTIFACT)
        is_revision = "MODE: REVISION" in latest_user_text.upper()
        needs_read = requires_read or is_revision
        write_tool_name = "edit_file" if is_revision else "create_file"

        # Helper to pick a single registered tool and append a clear step directive
        def _select_tool(name: str) -> list:
            return [t for t in request.tools if getattr(t, "name", None) == name]

        def _with_step_directive(active_tool: str) -> SystemMessage:
            base_prompt = request.system_message.text if request.system_message else ""
            if active_tool in {"create_file", "edit_file"}:
                detail = (
                    f"Execute all internal stages now and call `{active_tool}` with the COMPLETE, "
                    "authoritative Markdown deliverable (never write placeholders or stubs)."
                )
            else:
                detail = f"Call `{active_tool}` now to inspect the source artifact."
            directive = (
                f"\n\n[ACTIVE_STEP_CONSTRAINT]\n"
                f"For this step, ONLY `{active_tool}` is bound and permitted. {detail}"
            )
            return SystemMessage(content=base_prompt + directive)

        # Step 1 (when applicable): Read source/existing file first
        if needs_read and "read_file" not in completed_tools:
            print("[Tool Handoff] Step -> read_file")
            return handler(
                request.override(
                    tools=_select_tool("read_file"),
                    system_message=_with_step_directive("read_file"),
                    response_format=None,  # Hide SubAgentSummary until file is written
                    tool_choice="read_file",  # Pin function name at Groq API level
                )
            )

        # Step 2: Create new Markdown artifact (or edit existing artifact in REVISION mode)
        if write_tool_name not in completed_tools:
            print(f"[Tool Handoff] Step -> {write_tool_name}")
            return handler(
                request.override(
                    tools=_select_tool(write_tool_name),
                    system_message=_with_step_directive(write_tool_name),
                    response_format=None,  # Prevent premature SubAgentSummary before saving
                    tool_choice=write_tool_name,  # Pin function name at Groq API level
                )
            )

        # Step 3: Deliverable saved on disk -> expose ONLY SubAgentSummary to finish turn
        print("[Tool Handoff] Step -> SubAgentSummary")
        return handler(
            request.override(
                tools=[],
                tool_choice="any",
            )
        )

    return sequential_tool_handoff


# Pre-build handoff middlewares for direct-write (Pedagogy) and read-then-write (LX, PM)
peda_tool_handoff = make_tool_handoff_middleware(requires_read=False)
staged_tool_handoff = make_tool_handoff_middleware(requires_read=True)


# ---------------------------------------------------------------------------
# 2. Domain Planning Sub-Agents
# ---------------------------------------------------------------------------
# Pedagogy: create_file -> SubAgentSummary (or read_file -> edit_file -> SubAgentSummary on REVISION)
peda_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["pedagogy_engineer"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="pedagogical_agent",
    middleware=[peda_tool_handoff, retry_tool_use_failed],
)

# Product Manager: read_file -> create_file -> SubAgentSummary
pm_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["project_manager"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="project_manager",
    middleware=[staged_tool_handoff, retry_tool_use_failed],
)

# Learning Experience: read_file -> create_file -> SubAgentSummary
lx_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["learning_experience_engineer"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="learning_experience_agent",
    middleware=[staged_tool_handoff, retry_tool_use_failed],
)


# ---------------------------------------------------------------------------
# 3. Local Coding Deep Agent (directories are created lazily only when invoked)
# ---------------------------------------------------------------------------
local_workspace_dir = BASE_DIR / "workspace" / "outputs" / "code_implementation" / "workspace"
local_src_dir = BASE_DIR / "workspace" / "outputs" / "code_implementation" / "src"

coding_agent_rwlocal = create_deep_agent(
    model=coder_llm,
    backend=CompositeBackend(
        default=StateBackend(),
        routes={
            "/workspace/": FilesystemBackend(root_dir=str(local_workspace_dir), virtual_mode=True),
            "/src/": LocalShellBackend(root_dir=str(local_src_dir), virtual_mode=True),
        },
    ),
    middleware=[TodoListMiddleware()],
    checkpointer=InMemorySaver(),
    response_format=SubAgentSummary,
    name="coding_agent_local",
)


# ---------------------------------------------------------------------------
# 4. Remote Sandboxed Coding Deep Agent (enabled when LANGSMITH_API_KEY is set)
# ---------------------------------------------------------------------------
langsmith_key = os.getenv("LANGSMITH_API_KEY")
backend = None
coding_agent_rwsandbox = None


@tool(
    "fetch_file",
    description="Uploads specific files from the host environment to the LangSmith deep agent sandbox using their source and destination paths.",
)
def pull_host_files_to_sandbox(file_mappings: dict) -> str:
    """Uploads files from the local host environment into the deep agent's sandbox."""
    if backend is None:
        return "Error: LangSmith sandbox backend is not initialized."
    try:
        upload_list = []
        for host_path, sandbox_path in file_mappings.items():
            if not os.path.exists(host_path):
                return f"Error: Host file {host_path} does not exist."
            with open(host_path, "rb") as f:
                content = f.read()
            upload_list.append((sandbox_path, content))

        backend.upload_files(upload_list)
        return f"Successfully uploaded {len(upload_list)} files to the sandbox."
    except Exception as e:
        return f"Failed to upload files: {str(e)}"


@tool(
    "push_file",
    description="Downloads specific files or artifacts from the LangSmith deep agent sandbox to the host environment after task completion.",
)
def push_sandbox_files_to_host(file_mappings: dict) -> str:
    """Downloads files from the deep agent's sandbox into the local host environment."""
    if backend is None:
        return "Error: LangSmith sandbox backend is not initialized."
    try:
        sandbox_paths = list(file_mappings.keys())
        downloaded_files = backend.download_files(sandbox_paths)

        for sandbox_path, content in downloaded_files:
            host_path = file_mappings[sandbox_path]
            host_dir = os.path.dirname(host_path)
            if host_dir:
                os.makedirs(host_dir, exist_ok=True)
            with open(host_path, "wb") as f:
                f.write(content)

        return f"Successfully downloaded {len(downloaded_files)} files from the sandbox to the host environment."
    except Exception as e:
        return f"Failed to download files: {str(e)}"


sandbox_system_prompt = """
You are a sandboxed deep developer agent. Your operational workflow is as follows:
1. You receive a host file path and specific task instructions delegated from a parent agent.
2. You must use the 'fetch_file' tool to pull the required source files from the host environment into your isolated sandbox environment.
3. Execute the assigned development, editing, or analysis tasks strictly inside your sandbox environment.
4. Once your work is completed and verified, you must use the 'push_file' tool to export the final output artifacts from the sandbox back to the designated host environment path.
"""

if langsmith_key:
    client = SandboxClient(api_key=langsmith_key)
    ls_sandbox = client.create_sandbox()
    backend = LangSmithSandbox(sandbox=ls_sandbox)

    coding_agent_rwsandbox = create_deep_agent(
        model=coder_llm,
        system_prompt=sandbox_system_prompt,
        backend=backend,
        middleware=[TodoListMiddleware()],
        tools=[pull_host_files_to_sandbox, push_sandbox_files_to_host],
        checkpointer=InMemorySaver(),
        response_format=SubAgentSummary,
        name="coding_agent_sandbox",
    )
