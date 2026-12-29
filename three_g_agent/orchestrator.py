"""Orchestrator tools, orchestrator agent, and agent state inspection helper."""

import time

from langchain.agents import create_agent
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver

from .models import orc_llm, prompts
from .subagents import (
    coding_agent_rwlocal,
    coding_agent_rwsandbox,
    extract_input_filepath,
    generate_prd_batched,
    local_src_dir,
    local_workspace_dir,
    lx_agent,
    peda_agent,
    pm_agent,
)


# 1. Sub-Agent Tools for the Orchestrator
@tool
def ask_pedagogical_agent(query: str, thread_id: str = "peda_thread") -> str:
    """Consult the pedagogical agent for learning mechanics, curriculum mapping, or learning assessment."""
    print("[Rate-Limiter] Sleeping for 5 seconds to preserve RPM...")
    time.sleep(5)

    print(f"[Tool Call] Starting ask_pedagogical_agent with query: {query[:60]}...")
    config = {"configurable": {"thread_id": thread_id}}
    response = peda_agent.invoke({"messages": [("user", query)]}, config)
    print("[Tool Call] Successfully executed ask_pedagogical_agent.")
    return response["structured_response"]


@tool
def ask_lx_agent(query: str, thread_id: str = "lx_thread") -> str:
    """Consult the learning experience agent for defining the experience the learner should have."""
    print("[Rate-Limiter] Sleeping for 5 seconds to preserve RPM...")
    time.sleep(5)

    print(f"[Tool Call] Starting ask_lx_agent with query: {query[:60]}...")
    config = {"configurable": {"thread_id": thread_id}}
    response = lx_agent.invoke({"messages": [("user", query)]}, config)
    print("[Tool Call] Successfully executed ask_lx_agent.")
    return response["structured_response"]


@tool
def ask_pm_agent(query: str, thread_id: str = "pm_thread") -> str:
    """Consult the project management agent for translating specifications into behavioral criteria.

    For `NEW_ARTIFACT` dispatches containing `INPUT_FILEPATH:`, runs the low-TPM batched PRD
    generator (Groq Prompt Caching + Assistant Prefill continuation + `x-ratelimit-*` header pacing).
    Falls back to `pm_agent` (`read_file -> edit_file -> SubAgentSummary`) for `MODE: REVISION`.
    """
    print("[Rate-Limiter] Sleeping for 5 seconds to preserve RPM...")
    time.sleep(5)

    print(f"[Tool Call] Starting ask_pm_agent with query: {query[:60]}...")
    is_revision = "MODE: REVISION" in query.upper()
    input_filepath = extract_input_filepath(query)

    if not is_revision and input_filepath:
        summary = generate_prd_batched(lx_filepath=input_filepath, task_instruction=query)
        print("[Tool Call] Successfully executed ask_pm_agent (batched prefill engine).")
        return summary

    config = {"configurable": {"thread_id": thread_id}}
    response = pm_agent.invoke({"messages": [("user", query)]}, config)
    print("[Tool Call] Successfully executed ask_pm_agent.")
    return response["structured_response"]


@tool
def ask_coding_agent_local(query: str, thread_id: str = "coding_local_thread") -> str:
    """Consult the local coding agent to generate game code on the local filesystem."""
    local_workspace_dir.mkdir(parents=True, exist_ok=True)
    local_src_dir.mkdir(parents=True, exist_ok=True)

    print("[Rate-Limiter] Sleeping for 5 seconds to preserve RPM...")
    time.sleep(5)

    print(f"[Tool Call] Starting ask_coding_agent_local with query: {query[:60]}...")
    config = {"configurable": {"thread_id": thread_id}}
    response = coding_agent_rwlocal.invoke({"messages": [("user", query)]}, config)
    print("[Tool Call] Successfully executed ask_coding_agent_local.")
    return response["structured_response"]


@tool
def ask_coding_agent_sandbox(query: str, thread_id: str = "coding_sandbox_thread") -> str:
    """Consult the sandboxed coding agent to run development tasks safely in an isolated sandbox."""
    if coding_agent_rwsandbox is None:
        return "Error: coding_agent_rwsandbox is not initialized (set LANGSMITH_API_KEY)."

    print("[Rate-Limiter] Sleeping for 5 seconds to preserve RPM...")
    time.sleep(5)

    print(f"[Tool Call] Starting ask_coding_agent_sandbox with query: {query[:60]}...")
    config = {"configurable": {"thread_id": thread_id}}
    response = coding_agent_rwsandbox.invoke({"messages": [("user", query)]}, config)
    print("[Tool Call] Successfully executed ask_coding_agent_sandbox.")
    return response["structured_response"]


# 2. Orchestrator Agent
orc_tools = [
    ask_pedagogical_agent,
    ask_lx_agent,
    ask_pm_agent,
    ask_coding_agent_local,
    # ask_coding_agent_sandbox,
]

memory_orc = InMemorySaver()

orc_agent = create_agent(
    model=orc_llm,
    tools=orc_tools,
    system_prompt=prompts["orchestrator"],
    checkpointer=memory_orc,
    name="orchestrator_agent",
)


# 3. State Inspection Helper
def print_agent_values(agent, config):
    """Fetch the state of an agent for a given config and print all messages and tool calls."""
    try:
        state = agent.get_state(config)
        if not state or not state.values:
            print("No state values found for this agent configuration.")
            return

        messages = state.values.get("messages", [])
        for items in messages:
            print("Content: ", items.content)
            if items.additional_kwargs:
                for subitem in items.additional_kwargs:
                    if subitem == "tool_calls":
                        tool_calls = items.additional_kwargs[subitem]
                        call_count = range(len(tool_calls))
                        print(f"total {subitem}: ", len(call_count))
                        for call in call_count:
                            print(f"---{subitem} {call}---\n")
                            print("values: ", tool_calls[call]["function"].keys())
                            print("name: ", tool_calls[call]["function"].get("name"))
                            print("arguments: ", tool_calls[call]["function"].get("arguments"))
                    else:
                        print(f"{subitem}: ", items.additional_kwargs[subitem])
            print("\n\n---")
    except Exception as e:
        print(f"An error occurred while printing agent values: {str(e)}")
