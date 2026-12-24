"""Sub-agent definitions: Pedagogy, Learning Experience, Product Manager, and Coding DeepAgents."""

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
from langchain.agents.middleware import TodoListMiddleware
from langchain.agents.structured_output import ToolStrategy
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langsmith.sandbox import SandboxClient

from lc_tools.langtools import TOOLS, SubAgentSummary

from .models import (
    BASE_DIR,
    coder_llm,
    get_secret,
    planner_llm,
    prompts,
    retry_tool_use_failed,
)

# 1. Domain Planning Sub-Agents
peda_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["pedagogy_engineer"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="pedagogical_agent",
    middleware=[retry_tool_use_failed],
)

pm_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["project_manager"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="project_manager",
    middleware=[retry_tool_use_failed],
)

lx_agent = create_agent(
    model=planner_llm,
    tools=TOOLS,
    system_prompt=prompts["learning_experience_engineer"],
    checkpointer=InMemorySaver(),
    response_format=ToolStrategy(SubAgentSummary, handle_errors=True),
    name="learning_experience_agent",
    middleware=[retry_tool_use_failed],
)


# 2. Local Coding Deep Agent
local_workspace_dir = BASE_DIR / "workspace" / "outputs" / "code_implementation" / "workspace"
local_src_dir = BASE_DIR / "workspace" / "outputs" / "code_implementation" / "src"
local_workspace_dir.mkdir(parents=True, exist_ok=True)
local_src_dir.mkdir(parents=True, exist_ok=True)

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


# 3. Remote Sandboxed Coding Deep Agent (initialized when LANGSMITH_API_KEY / langsmith_key is available)
langsmith_key = get_secret("LANGSMITH_API_KEY", "langsmith_key")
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
