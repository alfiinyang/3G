"""Sub-agent definitions: Pedagogy, Learning Experience, Product Manager, and Coding DeepAgents.

Planning sub-agents (Pedagogy, LX, PM) use a deterministic sequential tool-handoff
middleware (`make_tool_handoff_middleware`) so the model only sees the single valid
tool for its current step rather than all filesystem tools at once.
"""

import os
import time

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
def make_tool_handoff_middleware(
    *,
    requires_read: bool,
    two_batch_sections: tuple[str, str] | None = None,
    batch_delay: float = 6.0,
):
    """Create a middleware that enforces deterministic, step-by-step tool handoffs.

    At each model call within the current user turn, completed `ToolMessage` outputs
    are inspected and `request.tools` / `request.response_format` are narrowed so
    only the current step's tool is bound:

    - `NEW_ARTIFACT` mode:
        * `requires_read=False` (Pedagogy):
            `create_file` -> `SubAgentSummary`
        * `requires_read=True`, single batch (LX):
            `read_file` -> `create_file` -> `SubAgentSummary`
        * `requires_read=True`, `two_batch_sections=(batch1, batch2)` (PM):
            `read_file` -> `create_file` (batch 1) -> [sleep] -> `append_file` (batch 2) -> `SubAgentSummary`
    - `REVISION` mode (all planning sub-agents):
        * `read_file` -> `edit_file` -> `SubAgentSummary`

    Args:
        requires_read: Whether `NEW_ARTIFACT` mode must read an upstream artifact
            via `read_file` before writing its deliverable.
        two_batch_sections: Optional `(batch_1_label, batch_2_label)` tuple splitting
            large deliverables (such as the 19-section PRD) across `create_file` and
            `append_file` to stay well below output-token and TPM ceilings.
        batch_delay: Seconds to sleep before the `append_file` LLM call to manage RPM/TPM.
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
            if m.name in {"create_file", "append_file", "edit_file"} and _is_tool_error(m)
        )

        # Fail-safe exit: if read_file failed twice or write/append failed 3 times,
        # unlock SubAgentSummary so the agent can report NEEDS_CLARIFICATION/FAILED cleanly.
        if read_errors >= 2 or write_errors >= 3:
            print("[Tool Handoff] Tool error threshold reached -> handing off to SubAgentSummary")
            return handler(request.override(tools=[], tool_choice="any"))

        # Select sequence based on MODE (REVISION vs NEW_ARTIFACT)
        is_revision = "MODE: REVISION" in latest_user_text.upper()
        needs_read = requires_read or is_revision
        use_two_batches = bool(two_batch_sections) and not is_revision
        write_tool_name = "edit_file" if is_revision else "create_file"

        def _select_tool(name: str) -> list:
            return [t for t in request.tools if getattr(t, "name", None) == name]

        def _with_step_directive(active_tool: str, extra_instruction: str) -> SystemMessage:
            base_prompt = request.system_message.text if request.system_message else ""
            directive = (
                f"\n\n[ACTIVE_STEP_CONSTRAINT]\n"
                f"For this step, ONLY `{active_tool}` is bound and permitted. {extra_instruction}"
            )
            return SystemMessage(content=base_prompt + directive)

        # Step 1 (when applicable): Read source/existing file first
        if needs_read and "read_file" not in completed_tools:
            print("[Tool Handoff] Step -> read_file")
            return handler(
                request.override(
                    tools=_select_tool("read_file"),
                    system_message=_with_step_directive(
                        "read_file",
                        "Call `read_file` now to inspect the source artifact.",
                    ),
                    response_format=None,
                    tool_choice="read_file",
                )
            )

        # Step 2: Create new Markdown artifact (Batch 1 if two-batch mode, else full document)
        if write_tool_name not in completed_tools:
            print(f"[Tool Handoff] Step -> {write_tool_name}")
            if use_two_batches and two_batch_sections is not None:
                batch_1_scope, batch_2_scope = two_batch_sections
                instruction = (
                    f"BATCH 1 OF 2: Write ONLY {batch_1_scope} in complete, thorough detail "
                    f"using `create_file` (set `overwrite=True` if needed). Do NOT write "
                    f"{batch_2_scope} yet, and NEVER abbreviate with '...' or '…'."
                )
            else:
                instruction = (
                    f"Execute all internal stages now and call `{write_tool_name}` with the "
                    "COMPLETE, authoritative Markdown deliverable (never write placeholders, "
                    "stubs, or '...' / '…' abbreviations)."
                )
            return handler(
                request.override(
                    tools=_select_tool(write_tool_name),
                    system_message=_with_step_directive(write_tool_name, instruction),
                    response_format=None,
                    tool_choice=write_tool_name,
                )
            )

        # Step 2b (two-batch mode only): Pause for RPM/TPM, then append Batch 2 via append_file
        if use_two_batches and two_batch_sections is not None and "append_file" not in completed_tools:
            if batch_delay > 0:
                print(
                    f"[Rate-Limiter] Sleeping for {batch_delay} seconds before Batch 2 "
                    "(append_file) to preserve RPM/TPM..."
                )
                time.sleep(batch_delay)
            _, batch_2_scope = two_batch_sections
            print("[Tool Handoff] Step -> append_file")
            return handler(
                request.override(
                    tools=_select_tool("append_file"),
                    system_message=_with_step_directive(
                        "append_file",
                        f"BATCH 2 OF 2: Call `append_file` on the exact same `file_path` you "
                        f"just created in Batch 1, passing ONLY {batch_2_scope} in complete, "
                        "thorough detail. NEVER abbreviate with '...' or '…'.",
                    ),
                    response_format=None,
                    tool_choice="append_file",
                )
            )

        # Final Step: Deliverable complete on disk -> expose ONLY SubAgentSummary to finish turn
        print("[Tool Handoff] Step -> SubAgentSummary")
        return handler(
            request.override(
                tools=[],
                tool_choice="any",
            )
        )

    return sequential_tool_handoff


# Pre-build handoff middlewares for Pedagogy, LX (single-write), and PM (2-batch write)
peda_tool_handoff = make_tool_handoff_middleware(requires_read=False)
lx_tool_handoff = make_tool_handoff_middleware(requires_read=True)
pm_tool_handoff = make_tool_handoff_middleware(
    requires_read=True,
    two_batch_sections=("SECTION_01 through SECTION_10", "SECTION_11 through SECTION_19"),
    batch_delay=6.0,
)


# ---------------------------------------------------------------------------
# 2. Domain Planning Sub-Agents
# ---------------------------------------------------------------------------
# Pedagogy: create_file -> SubAgentSummary
peda_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["pedagogy_engineer"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="pedagogical_agent",
    middleware=[peda_tool_handoff, retry_tool_use_failed],
)

# Product Manager (uses coder_llm = gpt-oss-120b + 2-batch create_file -> append_file):
# read_file -> create_file (SECTION_01..10) -> append_file (SECTION_11..19) -> SubAgentSummary
pm_agent = create_agent(
    model=coder_llm,
    tools=TOOLS,
    system_prompt=prompts["project_manager"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="project_manager",
    middleware=[pm_tool_handoff, retry_tool_use_failed],
)

# Learning Experience: read_file -> create_file -> SubAgentSummary
lx_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["learning_experience_engineer"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="learning_experience_agent",
    middleware=[lx_tool_handoff, retry_tool_use_failed],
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
