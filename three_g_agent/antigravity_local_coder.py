"""Local Antigravity SDK coding agent wrapper (`LocalAgentConfig` + `enable_sandbox=True`).

Wraps the local Google Antigravity `Agent` inside a single clean callable function
(`run_local_antigravity_agent`) that:
1. Configures `LocalAgentConfig` with `types.RunCommandConfig(enable_sandbox=True)`,
   workspace containment policies (`[*policy.workspace_only(...), policy.allow_all()]`),
   and `response_schema=SubAgentSummary`.
2. Reads the PM stage's PRD and builds the playable game directly on local disk under
   `./workspace/outputs/code_implementation/game/`.
3. Extracts the validated `SubAgentSummary` via `await response.structured_output()`,
   verifies the generated files on disk, and returns `SubAgentSummary` to the workflow.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from google.antigravity import (
    Agent,
    CapabilitiesConfig,
    LocalAgentConfig,
    policy,
    types,
)

from .langtools import SubAgentSummary
from .models import load_dotenv_file

# ---------------------------------------------------------------------------
# Local Antigravity SDK Configuration (API key loaded from .env or GEMINI_API_KEY)
# ---------------------------------------------------------------------------
MODEL = "gemini-4-hydrogen"

BASE_DIR = Path(__file__).resolve().parent.parent
CODE_IMPLEMENTATION_DIR = BASE_DIR / "workspace" / "outputs" / "code_implementation"


def _resolve_gemini_api_key() -> str:
    """Resolve `GEMINI_API_KEY` from `.env`, environment variables, or terminal input."""
    load_dotenv_file()
    key = (os.getenv("GEMINI_API_KEY") or "").strip().strip("\"'").strip()
    if not key and sys.stdin.isatty():
        key = input("Enter GEMINI_API_KEY: ").strip().strip("\"'").strip()
        if key:
            os.environ["GEMINI_API_KEY"] = key
    if not key:
        raise ValueError(
            "Missing GEMINI_API_KEY. Add it to `.env`, set the GEMINI_API_KEY environment "
            "variable, or pass `--gemini-api-key` on the command line."
        )
    return key


def _build_local_config(allowed_workspaces: list[str]) -> LocalAgentConfig:
    """Create `LocalAgentConfig` with OS command sandboxing (`enable_sandbox=True`)."""
    return LocalAgentConfig(
        api_key=_resolve_gemini_api_key(),
        model=MODEL,
        workspaces=allowed_workspaces,
        system_instructions=(
            "You are an expert game developer. Read the supplied PRD carefully and build "
            "a complete, self-contained, playable web game directly inside the target output "
            "directory. Verify your files locally before returning your final summary."
        ),
        capabilities=CapabilitiesConfig(
            run_command_config=types.RunCommandConfig(
                enable_sandbox=True,
            )
        ),
        # `policy.workspace_only(...)` returns `list[Policy]`, so unpack it alongside `allow_all()`
        policies=[
            *policy.workspace_only(allowed_workspaces),
            policy.allow_all(),
        ],
        response_schema=SubAgentSummary,
    )


def _collect_generated_files(output_dir: Path) -> list[str]:
    """Return sorted workspace-relative POSIX paths of all files written under `output_dir`."""
    if not output_dir.is_dir():
        return []

    collected: list[str] = []
    for file_path in output_dir.rglob("*"):
        if not file_path.is_file():
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in file_path.parts):
            continue
        try:
            rel_posix = f"./{file_path.resolve().relative_to(BASE_DIR).as_posix()}"
        except ValueError:
            rel_posix = file_path.resolve().as_posix()
        collected.append(rel_posix)

    collected.sort()
    return collected


async def _execute_agent_async(
    prd_path: Path,
    game_output_dir: Path,
    allowed_workspaces: list[str],
) -> SubAgentSummary:
    """Spawn the sandboxed local Antigravity `Agent` and extract its `SubAgentSummary`."""
    config = _build_local_config(allowed_workspaces)
    coding_prompt = (
        f"Read the Product Requirements Document (PRD) at `{prd_path.as_posix()}`.\n"
        f"Implement the complete, playable web game specified by the PRD directly inside "
        f"`{game_output_dir.as_posix()}` (including all HTML, CSS, JS/code modules, JSON data, "
        "and inline SVG/Canvas assets so it runs out of the box).\n"
        "Verify all generated files for syntax or runtime errors, then return your final "
        "structured summary with `status='SUCCESS'` and the created filepaths."
    )

    print(
        f"[Antigravity Local] Spawning local agent (model={MODEL}, enable_sandbox=True)..."
    )
    async with Agent(config) as agent:
        response = await agent.chat(coding_prompt)
        structured = await response.structured_output()
        if isinstance(structured, SubAgentSummary):
            return structured
        if isinstance(structured, dict):
            return SubAgentSummary.model_validate(structured)
        raw_text = await response.text()
        return SubAgentSummary.model_validate_json(raw_text)


def run_local_antigravity_agent(prd_filepath: str) -> SubAgentSummary:
    """Run the local sandboxed Antigravity coding agent on `prd_filepath` and return `SubAgentSummary`.

    This is the single wrapper function invoked by `run_coding` in `3g_workflow.py`
    (analogous to `ask_pedagogical_agent`, `ask_lx_agent`, and `ask_pm_agent`).

    Args:
        prd_filepath: Path to the Markdown PRD generated by the PM stage.

    Returns:
        A validated `SubAgentSummary` reporting `"SUCCESS"` (with verified local filepaths
        under `./workspace/outputs/code_implementation/game/`) or `"FAILED"`.
    """
    prd_path = Path(prd_filepath).expanduser().resolve() if prd_filepath else Path()
    if not prd_path.is_file() or prd_path.stat().st_size == 0:
        return SubAgentSummary(
            status="FAILED",
            filepaths=[],
            bullet_points=[f"PRD file missing or empty at '{prd_filepath}'."],
        )

    game_output_dir = CODE_IMPLEMENTATION_DIR / "game"
    game_output_dir.mkdir(parents=True, exist_ok=True)
    allowed_workspaces = [
        str(CODE_IMPLEMENTATION_DIR.resolve()),
        str(prd_path.parent.resolve()),
    ]

    try:
        agent_summary = asyncio.run(
            _execute_agent_async(prd_path, game_output_dir, allowed_workspaces)
        )
    except Exception as exc:
        return SubAgentSummary(
            status="FAILED",
            filepaths=[],
            bullet_points=[f"Local Antigravity coding stage failed: {exc}"],
        )

    disk_files = _collect_generated_files(game_output_dir)
    if not disk_files:
        return SubAgentSummary(
            status="FAILED",
            filepaths=[],
            bullet_points=[
                *agent_summary.bullet_points,
                "Local Antigravity agent finished, but no files were written to "
                "./workspace/outputs/code_implementation/game/.",
            ],
            clarification_question=agent_summary.clarification_question,
        )

    final_status = (
        "SUCCESS"
        if agent_summary.status.upper() in {"SUCCESS", "COMPLETE"}
        else agent_summary.status
    )
    return SubAgentSummary(
        status=final_status,
        filepaths=disk_files,
        bullet_points=agent_summary.bullet_points
        or [
            f"Implemented {len(disk_files)} game file(s) locally via Antigravity LocalAgentConfig (enable_sandbox=True)."
        ],
        clarification_question=agent_summary.clarification_question,
    )
