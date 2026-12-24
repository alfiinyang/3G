"""Sequential LangGraph workflow for 3G: Query Rewriter -> Pedagogy -> LX -> PM -> Local Coder -> Summary."""

import argparse
import getpass
import os
import shutil
import sys
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel

# Allow passing --groq-api-key directly from the terminal before models initialize on import
if "--groq-api-key" in sys.argv:
    _idx = sys.argv.index("--groq-api-key")
    if _idx + 1 < len(sys.argv):
        os.environ["GROQ_API_KEY"] = sys.argv[_idx + 1]
elif (
    __name__ == "__main__"
    and "--help" not in sys.argv
    and "-h" not in sys.argv
    and not os.getenv("GROQ_API_KEY")
):
    os.environ["GROQ_API_KEY"] = getpass.getpass("Enter GROQ_API_KEY: ").strip()

from three_g_agent.langtools import SubAgentSummary
from three_g_agent.models import planner_llm
from three_g_agent.orchestrator import (
    ask_coding_agent_local,
    ask_lx_agent,
    ask_pedagogical_agent,
    ask_pm_agent,
)
from three_g_agent.subagents import local_workspace_dir

# from three_g_agent.subagents import (
#     coding_agent_rwlocal,
#     lx_agent,
#     peda_agent,
#     pm_agent,
# )


class State(TypedDict, total=False):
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
    query: str


def _format_summary(stage_label: str, summary: SubAgentSummary) -> str:
    lines = [f"[{stage_label}] Status: {summary.status}"]
    if summary.filepaths:
        lines.append("Files: " + ", ".join(summary.filepaths))
    for bp in summary.bullet_points:
        lines.append(f"- {bp}")
    if summary.clarification_question:
        lines.append(f"Clarification Needed: {summary.clarification_question}")
    return "\n".join(lines)


def _should_continue(summary: SubAgentSummary) -> bool:
    return (
        summary.status.upper() in {"COMPLETE", "SUCCESS"}
        and bool(summary.filepaths)
    )


def rewrite_query(state: State) -> dict:
    """Simplify the user query and make it more concise."""
    system_prompt = (
        "Simplify the user's game-based learning request and make it clear and concise. "
        "Preserve all key parameters: target audience/age, subject/topic, learning goal, "
        "preferred platform or tech stack, and constraints. Strip conversational filler."
    )
    response = planner_llm.with_structured_output(RewrittenQuery).invoke([
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": state["question"]},
    ])
    print(f"[Rewriter] Concise query: {response.query}")
    return {"rewritten_query": response.query}


def run_pedagogy(state: State) -> dict:
    """Stage 1: Generate the pedagogical plan from the rewritten query."""
    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"TASK: {state['rewritten_query']}\n"
        "Save the complete pedagogical plan under ./workspace/outputs/pedagogical_design/."
    )
    summary: SubAgentSummary = ask_pedagogical_agent.invoke({"query": prompt})
    stage_file = summary.filepaths[0] if summary.filepaths else ""
    return {
        "pedagogy_summary": summary,
        "current_stage_file": stage_file,
        "status": summary.status,
        "answer": _format_summary("Pedagogy", summary),
    }


def run_lx(state: State) -> dict:
    """Stage 2: Transform the pedagogical plan into a learner-experience specification."""
    input_file = state["current_stage_file"]
    stem = Path(input_file).stem
    target_path = f"./workspace/outputs/learner_experience_design/{stem}_lx.md"
    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"INPUT_FILEPATH: {input_file}\n"
        f"TASK: Read the pedagogical plan at INPUT_FILEPATH and write the complete "
        f"learner-experience specification to {target_path}."
    )
    summary: SubAgentSummary = ask_lx_agent.invoke({"query": prompt})
    stage_file = summary.filepaths[0] if summary.filepaths else ""
    return {
        "lx_summary": summary,
        "current_stage_file": stage_file,
        "status": summary.status,
        "answer": _format_summary("Learning Experience", summary),
    }


def run_pm(state: State) -> dict:
    """Stage 3: Translate the learner-experience specification into a software engineering PRD."""
    input_file = state["current_stage_file"]
    stem = Path(input_file).stem.removesuffix("_lx")
    target_path = f"./workspace/outputs/product_requirements/{stem}_prd.md"
    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"INPUT_FILEPATH: {input_file}\n"
        f"TARGET_PATH: {target_path}\n"
        "TASK: Read the learner-experience specification at INPUT_FILEPATH and produce "
        "the complete 19-section software engineering PRD at TARGET_PATH."
    )
    summary: SubAgentSummary = ask_pm_agent.invoke({"query": prompt})
    stage_file = summary.filepaths[0] if summary.filepaths else ""
    return {
        "pm_summary": summary,
        "current_stage_file": stage_file,
        "status": summary.status,
        "answer": _format_summary("Product Management", summary),
    }


def run_coding_local(state: State) -> dict:
    """Stage 4: Implement the game code locally from the PRD."""
    prd_host_path = Path(state["current_stage_file"]).expanduser().resolve()
    virtual_prd_path = f"/workspace/{prd_host_path.name}"
    if prd_host_path.is_file():
        local_workspace_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(prd_host_path, local_workspace_dir / prd_host_path.name)

    prompt = (
        "MODE: NEW_ARTIFACT\n"
        f"INPUT_FILEPATH: {virtual_prd_path}\n"
        "TASK: Read the PRD at INPUT_FILEPATH and implement the complete playable game "
        "inside /src/ following all specifications and acceptance criteria."
    )
    summary: SubAgentSummary = ask_coding_agent_local.invoke({"query": prompt})
    return {
        "coding_summary": summary,
        "current_stage_file": summary.filepaths[0] if summary.filepaths else state["current_stage_file"],
        "status": summary.status,
    }


def run_summary(state: State) -> dict:
    """Final stage: Tell the user that coding_local is complete."""
    return {"answer": "coding_local is complete."}


def route_after_pedagogy(state: State) -> str:
    return "lx" if _should_continue(state["pedagogy_summary"]) else END


def route_after_lx(state: State) -> str:
    return "pm" if _should_continue(state["lx_summary"]) else END


def route_after_pm(state: State) -> str:
    return "coding_local" if _should_continue(state["pm_summary"]) else END


workflow = (
    StateGraph(State)
    .add_node("rewrite", rewrite_query)
    .add_node("pedagogy", run_pedagogy)
    .add_node("lx", run_lx)
    .add_node("pm", run_pm)
    .add_node("coding_local", run_coding_local)
    .add_node("summary", run_summary)
    .add_edge(START, "rewrite")
    .add_edge("rewrite", "pedagogy")
    .add_conditional_edges("pedagogy", route_after_pedagogy, {"lx": "lx", END: END})
    .add_conditional_edges("lx", route_after_lx, {"pm": "pm", END: END})
    .add_conditional_edges("pm", route_after_pm, {"coding_local": "coding_local", END: END})
    .add_edge("coding_local", "summary")
    .add_edge("summary", END)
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
        help="Groq API key (overrides GROQ_API_KEY environment variable).",
    )
    args = parser.parse_args()

    user_question = args.question or input("Enter your game request: ").strip()
    result = workflow.invoke({"question": user_question})
    print("\n" + result["answer"])
