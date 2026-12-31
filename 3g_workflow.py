"""Sequential LangGraph workflow for 3G: Query Rewriter -> Pedagogy -> LX -> PM -> Antigravity Coder.

Stage overview:
1. `rewrite`   (`rewrite_query`): Simplifies the user prompt into a concise spec and creates an isolated `run_id`.
2. `pedagogy`  (`run_pedagogy`): Generates the pedagogical plan (`create_file` -> `SubAgentSummary`).
3. `lx`        (`run_lx`): Transforms the pedagogical plan into a learner-experience spec (`read_file` -> `create_file` -> `SubAgentSummary`).
4. `pm`        (`run_pm`): Generates the 19-section PRD via 3 flat-TPM batches with Prompt Caching, ID Ledger, and Header Pacing.
5. `coding`    (`run_coding`): Final node—calls `run_local_antigravity_agent` (`LocalAgentConfig` with `enable_sandbox=True`
               and `response_schema=SubAgentSummary`), writing the game directly into `./workspace/outputs/code_implementation/game/`
               and updating the workflow `State` identically to the upstream nodes.
               (`three_g_agent/antigravity_coder.py` is preserved alongside it for remote Interactions API runs.)
"""

import argparse
import os
import sys
import uuid
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel


def _clean_key(raw: str) -> str:
    """Strip whitespace, surrounding quotes, `GROQ_API_KEY=` prefixes, and control bytes."""
    key = raw.strip().strip("\"'").strip()
    if key.upper().startswith("GROQ_API_KEY="):
        key = key.split("=", 1)[1].strip().strip("\"'").strip()
    return "".join(ch for ch in key if ch.isprintable())


def _preload_dotenv_and_cli_keys() -> None:
    """Load `.env` and CLI key overrides before `three_g_agent.models` initializes LLMs."""
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.is_file():
        for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), _clean_key(v)
            if k and v and not os.getenv(k):
                os.environ[k] = v

    for flag, env_var in (("--groq-api-key", "GROQ_API_KEY"), ("--gemini-api-key", "GEMINI_API_KEY")):
        if flag in sys.argv:
            idx = sys.argv.index(flag)
            if idx + 1 < len(sys.argv):
                os.environ[env_var] = _clean_key(sys.argv[idx + 1])

    if (
        __name__ == "__main__"
        and "--help" not in sys.argv
        and "-h" not in sys.argv
        and not _clean_key(os.getenv("GROQ_API_KEY", "")).startswith("gsk_")
    ):
        os.environ["GROQ_API_KEY"] = _clean_key(input("Enter GROQ_API_KEY (gsk_...): "))


_preload_dotenv_and_cli_keys()

# Remote Interactions API coder is preserved in `three_g_agent.antigravity_coder`
# from three_g_agent.antigravity_coder import run_coding_antigravity
from three_g_agent.antigravity_local_coder import run_local_antigravity_agent
from three_g_agent.langtools import SubAgentSummary
from three_g_agent.models import BASE_DIR, planner_llm
from three_g_agent.orchestrator import (
    ask_lx_agent,
    ask_pedagogical_agent,
    ask_pm_agent,
)


class State(TypedDict, total=False):
    """Shared state passed across the sequential 3G workflow nodes."""

    run_id: str
    question: str
    rewritten_query: str
    current_stage_file: str
    pedagogy_summary: SubAgentSummary
    lx_summary: SubAgentSummary
    pm_summary: SubAgentSummary
    coding_summary: SubAgentSummary
    status: str
    answer: str


class RewrittenQuery(BaseModel):
    """Structured output schema for the concise rewritten user query."""

    query: str


def _format_summary(stage_label: str, summary: SubAgentSummary) -> str:
    """Format a stage's `SubAgentSummary` into a readable status message."""
    lines = [f"[{stage_label}] Status: {summary.status}"]
    if summary.filepaths:
        lines.append("Files: " + ", ".join(summary.filepaths))
    for bp in summary.bullet_points:
        lines.append(f"- {bp}")
    if summary.clarification_question:
        lines.append(f"Clarification Needed: {summary.clarification_question}")
    return "\n".join(lines)


def _resolve_stage_artifact(summary: SubAgentSummary) -> str:
    """Verify the primary Markdown artifact on disk and return a clean relative POSIX path.

    Returning `./workspace/outputs/...` (with forward slashes instead of a Windows
    `C:\\Users\\...` backslash path) prevents path-escaping errors when downstream
    sub-agents call `read_file`.
    """
    for raw_path in summary.filepaths:
        candidate = Path(raw_path).expanduser().resolve()
        if candidate.is_file() and candidate.stat().st_size > 0:
            try:
                rel = candidate.relative_to(BASE_DIR).as_posix()
                return f"./{rel}"
            except ValueError:
                return candidate.as_posix()
    return ""


def _should_continue(summary: SubAgentSummary, stage_file: str) -> bool:
    """Advance to the next workflow node only when the stage succeeded and its artifact exists."""
    return (
        summary.status.upper() in {"COMPLETE", "SUCCESS"}
        and bool(stage_file)
    )


def rewrite_query(state: State) -> dict:
    """Entry stage: Simplify the user query, fill sensible defaults, and initialize `run_id`."""
    system_prompt = (
        "Simplify the user's game-based learning request into a clear, concise specification. "
        "Preserve target audience/age, subject/topic, learning goal, platform/tech stack "
        "(default to single-page HTML5/JS web game if unspecified), and constraints. "
        "Remove conversational filler so downstream agents can generate deliverables directly."
    )
    response = planner_llm.with_structured_output(RewrittenQuery).invoke([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": state["question"]},
    ])
    run_id = state.get("run_id") or uuid.uuid4().hex[:8]
    print(f"[Rewriter] (run={run_id}) Concise query: {response.query}")
    return {
        "run_id": run_id,
        "rewritten_query": response.query,
    }


def run_pedagogy(state: State) -> dict:
    """Stage 1: Pedagogy sub-agent (`create_file` -> `SubAgentSummary`)."""
    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"TASK: {state['rewritten_query']}"
    )
    summary: SubAgentSummary = ask_pedagogical_agent.invoke({
        "query": prompt,
        "thread_id": f"peda_{state['run_id']}",
    })
    stage_file = _resolve_stage_artifact(summary)
    return {
        "pedagogy_summary": summary,
        "current_stage_file": stage_file,
        "status": summary.status,
        "answer": _format_summary("Pedagogy", summary),
    }


def run_lx(state: State) -> dict:
    """Stage 2: Learning Experience sub-agent (`read_file` -> `create_file` -> `SubAgentSummary`)."""
    input_file = state["current_stage_file"]
    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"INPUT_FILEPATH: {input_file}\n"
        "TASK: Read the pedagogical plan at INPUT_FILEPATH and create the complete "
        "learner-experience specification."
    )
    summary: SubAgentSummary = ask_lx_agent.invoke({
        "query": prompt,
        "thread_id": f"lx_{state['run_id']}",
    })
    stage_file = _resolve_stage_artifact(summary)
    return {
        "lx_summary": summary,
        "current_stage_file": stage_file,
        "status": summary.status,
        "answer": _format_summary("Learning Experience", summary),
    }


def run_pm(state: State) -> dict:
    """Stage 3: Product Manager batched PRD stage (Frozen-Prefix Prompt Caching + ID Ledger + TPM Header Pacing)."""
    input_file = state["current_stage_file"]
    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"INPUT_FILEPATH: {input_file}\n"
        "TASK: Read the learner-experience specification at INPUT_FILEPATH and produce "
        "the complete software engineering PRD."
    )
    summary: SubAgentSummary = ask_pm_agent.invoke({
        "query": prompt,
        "thread_id": f"pm_{state['run_id']}",
    })
    stage_file = _resolve_stage_artifact(summary)
    return {
        "pm_summary": summary,
        "current_stage_file": stage_file,
        "status": summary.status,
        "answer": _format_summary("Product Management", summary),
    }


def run_coding(state: State) -> dict:
    """Stage 4 (Final Node): Local sandboxed Antigravity coding agent (`LocalAgentConfig`, `enable_sandbox=True`)."""
    summary: SubAgentSummary = run_local_antigravity_agent(state["current_stage_file"])
    primary_file = summary.filepaths[0] if summary.filepaths else state.get("current_stage_file", "")
    return {
        "coding_summary": summary,
        "current_stage_file": primary_file,
        "status": summary.status,
        "answer": _format_summary("Antigravity Local Coding", summary),
    }


def route_after_pedagogy(state: State) -> str:
    """Continue to LX only if Pedagogy completed and wrote its artifact on disk."""
    return "lx" if _should_continue(state["pedagogy_summary"], state["current_stage_file"]) else END


def route_after_lx(state: State) -> str:
    """Continue to PM only if LX completed and wrote its artifact on disk."""
    return "pm" if _should_continue(state["lx_summary"], state["current_stage_file"]) else END


def route_after_pm(state: State) -> str:
    """Continue to the final Antigravity coding node only if PM completed and wrote its PRD on disk."""
    return "coding" if _should_continue(state["pm_summary"], state["current_stage_file"]) else END


# Assemble the sequential workflow with `coding` (LocalAgentConfig + enable_sandbox=True) as the final node
workflow = (
    StateGraph(State)
    .add_node("rewrite", rewrite_query)
    .add_node("pedagogy", run_pedagogy)
    .add_node("lx", run_lx)
    .add_node("pm", run_pm)
    .add_node("coding", run_coding)
    .add_edge(START, "rewrite")
    .add_edge("rewrite", "pedagogy")
    .add_conditional_edges("pedagogy", route_after_pedagogy, {"lx": "lx", END: END})
    .add_conditional_edges("lx", route_after_lx, {"pm": "pm", END: END})
    .add_conditional_edges("pm", route_after_pm, {"coding": "coding", END: END})
    .add_edge("coding", END)
    .compile()
)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run the 3G sequential LangGraph workflow.")
    parser.add_argument(
        "question",
        nargs="?",
        help="User game idea/request (omit to enter interactively).",
    )
    parser.add_argument(
        "--groq-api-key",
        help="Groq API key (overrides .env and GROQ_API_KEY environment variable).",
    )
    parser.add_argument(
        "--gemini-api-key",
        help="Gemini API key for the Antigravity coding node (overrides .env and GEMINI_API_KEY).",
    )
    args = parser.parse_args()

    user_question = args.question or input("Enter your game request: ").strip()
    result = workflow.invoke({"question": user_question})
    print("\n" + result["answer"])
