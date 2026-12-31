"""Antigravity Interactions API coding node for the 3G workflow.

Uses the Gemini Interactions API (`agent="antigravity-preview-09-2026"`) directly—without
creating a named/saved custom agent—to:
1. Seed the PM stage's generated PRD Markdown inline into a remote Linux sandbox.
2. Instruct the Antigravity agent to implement and verify the complete playable game.
3. Download the remote sandbox tar snapshot and extract generated files into
   `./workspace/outputs/code_implementation/`.
4. Return a LangGraph state update (`coding_summary`, `current_stage_file`, `status`, `answer`)
   matching the exact contract of the upstream workflow nodes.
"""

from __future__ import annotations

import io
import os
import sys
import tarfile
from pathlib import Path
from typing import Any

import httpx
from google import genai

from .langtools import SubAgentSummary
from .models import load_dotenv_file

# ---------------------------------------------------------------------------
# Gemini Interactions API Configuration (API key loaded from .env or GEMINI_API_KEY)
# ---------------------------------------------------------------------------
AGENT = "antigravity-preview-09-2026"

BASE_DIR = Path(__file__).resolve().parent.parent
CODE_IMPLEMENTATION_DIR = BASE_DIR / "workspace" / "outputs" / "code_implementation"

# Inline environment sources support up to 75 KB per file in the Interactions API.
MAX_INLINE_PRD_BYTES = 75 * 1024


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


def _format_coding_summary(summary: SubAgentSummary) -> str:
    """Format a `SubAgentSummary` into a human-readable final workflow status report."""
    lines = [f"[Antigravity Coding] Status: {summary.status}"]
    if summary.filepaths:
        lines.append("Files: " + ", ".join(summary.filepaths))
    for bp in summary.bullet_points:
        lines.append(f"- {bp}")
    if summary.clarification_question:
        lines.append(f"Clarification Needed: {summary.clarification_question}")
    return "\n".join(lines)


def load_prd_environment(prd_path: Path) -> tuple[dict[str, Any], str]:
    """Read the PM stage's PRD from disk and build the inline remote `environment` payload.

    Args:
        prd_path: Resolved local path to the generated PRD Markdown file.

    Returns:
        A `(environment_config, sandbox_prd_target)` tuple where `environment_config`
        mounts the PRD inline at `sandbox_prd_target` (e.g. `/workspace/game_prd.md`)
        inside the Antigravity remote sandbox before the agent starts.

    Raises:
        FileNotFoundError: If `prd_path` does not exist on disk.
        ValueError: If the PRD is empty or exceeds the 75 KB inline source limit.
    """
    if not prd_path.is_file():
        raise FileNotFoundError(f"PRD file not found at '{prd_path}'.")

    prd_content = prd_path.read_text(encoding="utf-8", errors="replace")
    if not prd_content.strip():
        raise ValueError(f"PRD file '{prd_path}' is empty.")

    prd_bytes = len(prd_content.encode("utf-8"))
    if prd_bytes > MAX_INLINE_PRD_BYTES:
        raise ValueError(
            f"PRD size ({prd_bytes} bytes) exceeds the 75 KB inline source limit ({MAX_INLINE_PRD_BYTES} bytes)."
        )

    sandbox_target = f"/workspace/{prd_path.name}"
    environment_config: dict[str, Any] = {
        "type": "remote",
        "sources": [
            {
                "type": "inline",
                "content": prd_content,
                "target": sandbox_target,
            }
        ],
    }
    return environment_config, sandbox_target


def run_antigravity_interaction(
    environment_config: dict[str, Any],
    sandbox_prd_target: str,
):
    """Execute the Antigravity coding agent via the `v1beta` Interactions API.

    Initializes the GenAI client with `api_version="v1beta"` (required for remote
    sandbox `environment` support) and invokes `client.interactions.create` directly
    against `AGENT` without registering a persistent named agent.

    Args:
        environment_config: Remote environment dictionary containing the inline PRD source.
        sandbox_prd_target: Path where the PRD is mounted inside the remote sandbox.

    Returns:
        The completed `Interaction` object containing `status`, `environment_id`,
        and `output_text`.
    """
    api_key = _resolve_gemini_api_key()

    # `environment` requires the v1beta Gemini API endpoint
    client = genai.Client(
        api_key=api_key,
        http_options={"api_version": "v1beta"},
    )

    coding_prompt = (
        f"Read the Product Requirements Document (PRD) located at `{sandbox_prd_target}`. "
        "Implement the complete, playable game specified by the PRD inside `/workspace/game/` "
        "(including all HTML, CSS, JavaScript/code modules, configuration JSONs, and fallback "
        "SVG/Canvas assets needed so the game runs out of the box). "
        "Verify your generated files inside the sandbox for syntax or runtime issues, then "
        "list every file you created under `/workspace/game/`."
    )

    print(f"[Antigravity] Starting remote sandbox coding interaction ({AGENT})...")
    # In google-genai's Interactions API, `response_format` expects a JSON Schema dict
    # (via `SubAgentSummary.model_json_schema()`) paired with `response_mime_type="application/json"`.
    interaction = client.interactions.create(
        agent=AGENT,
        input=coding_prompt,
        environment=environment_config,
        response_format=SubAgentSummary.model_json_schema(),
        store=True,
        agent_config={
            "type": "antigravity",
            "model": "gemini-4-hydrogen",
        },
        response_mime_type="application/json",
    )
    print(
        f"[Antigravity] Interaction finished | status={interaction.status} | "
        f"environment_id={interaction.environment_id}"
    )
    return interaction


def download_sandbox_snapshot(
    environment_id: str,
    output_dir: Path = CODE_IMPLEMENTATION_DIR,
    *,
    exclude_filenames: set[str] | None = None,
) -> list[str]:
    """Download the remote sandbox tar snapshot and extract generated files locally.

    Fetches `files/environment-{environment_id}:download?alt=media` from the Gemini
    `v1beta` endpoint and unpacks regular project files into `output_dir`
    (`./workspace/outputs/code_implementation/`), skipping hidden environment metadata,
    unsafe traversal paths, and the seeded input PRD file.

    Args:
        environment_id: Sandbox `environment_id` returned by `interaction.environment_id`.
        output_dir: Local host directory where generated code files should be saved.
        exclude_filenames: Optional set of filenames (such as the seeded PRD) to skip
            when extracting build deliverables.

    Returns:
        Sorted list of workspace-relative POSIX filepaths extracted to `output_dir`.
    """
    excluded = exclude_filenames or set()
    download_url = (
        f"https://generativelanguage.googleapis.com/v1beta/"
        f"files/environment-{environment_id}:download?alt=media"
    )

    api_key = _resolve_gemini_api_key()
    print(f"[Antigravity] Downloading sandbox snapshot for environment '{environment_id}'...")
    response = httpx.get(
        download_url,
        headers={"x-goog-api-key": api_key},
        follow_redirects=True,
        timeout=120.0,
    )
    response.raise_for_status()

    if not response.content:
        raise RuntimeError(
            f"Sandbox snapshot for environment '{environment_id}' returned 0 bytes."
        )

    extracted_paths: list[str] = []
    resolved_output_root = output_dir.resolve()

    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:*") as tar:
        for member in tar.getmembers():
            # Extract regular files only (skip directories, symlinks, sockets, fifos)
            if not member.isfile():
                continue

            # Normalize archive member path (e.g. "./game/index.html" -> "game/index.html")
            clean_rel = member.name.lstrip("./").lstrip("/")
            if not clean_rel:
                continue

            rel_parts = Path(clean_rel).parts
            # Skip path traversal attempts, hidden dotfiles/caches, and Python bytecode
            if (
                ".." in rel_parts
                or any(part.startswith(".") for part in rel_parts)
                or "__pycache__" in rel_parts
            ):
                continue

            # Strip leading `workspace/` if the archive includes the sandbox root folder name
            if len(rel_parts) > 1 and rel_parts[0] == "workspace":
                rel_parts = rel_parts[1:]

            rel_path = Path(*rel_parts)
            # Skip the inline-seeded PRD input file so only generated deliverables are saved
            if len(rel_parts) == 1 and rel_path.name in excluded:
                continue

            dest_path = (resolved_output_root / rel_path).resolve()
            # Enforce that the target stays strictly within `output_dir`
            if not str(dest_path).startswith(str(resolved_output_root)):
                continue

            file_obj = tar.extractfile(member)
            if file_obj is None:
                continue

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(file_obj.read())

            try:
                rel_posix = f"./{dest_path.relative_to(BASE_DIR).as_posix()}"
            except ValueError:
                rel_posix = dest_path.as_posix()
            extracted_paths.append(rel_posix)

    extracted_paths.sort()
    print(
        f"[Antigravity] Extracted {len(extracted_paths)} file(s) to '{resolved_output_root}'."
    )
    return extracted_paths


def run_coding_antigravity(state: dict[str, Any]) -> dict[str, Any]:
    """Final LangGraph workflow node: build game code in Antigravity and download deliverables.

    Workflow steps:
    1. Validate `state["current_stage_file"]` (the PRD produced by `run_pm`) and construct
       the inline remote sandbox environment via `load_prd_environment`.
    2. Run the Antigravity coding interaction via `run_antigravity_interaction`.
    3. Verify `interaction.status == "completed"` and download/extract all generated files
       from `interaction.environment_id` into `./workspace/outputs/code_implementation/`
       via `download_sandbox_snapshot`.
    4. Populate and return `coding_summary` (`SubAgentSummary`), `current_stage_file`,
       `status` (`"SUCCESS"` or `"FAILED"`), and `answer` for the `StateGraph`.
    """
    raw_prd_path = state.get("current_stage_file", "")
    prd_path = Path(raw_prd_path).expanduser().resolve() if raw_prd_path else Path()

    try:
        # Substep 1: Mount the PM PRD inline into the remote sandbox environment config
        env_config, sandbox_prd_target = load_prd_environment(prd_path)

        # Substep 2: Run the Antigravity agent interaction
        interaction = run_antigravity_interaction(env_config, sandbox_prd_target)

        if interaction.status != "completed":
            summary = SubAgentSummary(
                status="FAILED",
                filepaths=[],
                bullet_points=[
                    f"Antigravity interaction ended with non-completed status: '{interaction.status}'.",
                    f"Interaction ID: {interaction.id} | Environment ID: {interaction.environment_id}",
                ],
            )
            return {
                "coding_summary": summary,
                "current_stage_file": state.get("current_stage_file", ""),
                "status": summary.status,
                "answer": _format_coding_summary(summary),
            }

        if not interaction.environment_id:
            summary = SubAgentSummary(
                status="FAILED",
                filepaths=[],
                bullet_points=[
                    "Antigravity interaction completed but returned no `environment_id` for snapshot download."
                ],
            )
            return {
                "coding_summary": summary,
                "current_stage_file": state.get("current_stage_file", ""),
                "status": summary.status,
                "answer": _format_coding_summary(summary),
            }

        # Substep 3: Download the remote sandbox snapshot to ./workspace/outputs/code_implementation/
        saved_files = download_sandbox_snapshot(
            environment_id=interaction.environment_id,
            output_dir=CODE_IMPLEMENTATION_DIR,
            exclude_filenames={prd_path.name},
        )

        if not saved_files:
            summary = SubAgentSummary(
                status="FAILED",
                filepaths=[],
                bullet_points=[
                    f"Antigravity interaction completed (env={interaction.environment_id}), "
                    "but no generated game files were found in the sandbox snapshot."
                ],
            )
            return {
                "coding_summary": summary,
                "current_stage_file": state.get("current_stage_file", ""),
                "status": summary.status,
                "answer": _format_coding_summary(summary),
            }

        # Substep 4: Parse structured SubAgentSummary from `interaction.output_text` when present,
        # overriding `filepaths` with the verified local host paths extracted from the snapshot.
        agent_bullets: list[str] = []
        if getattr(interaction, "output_text", None):
            try:
                parsed = SubAgentSummary.model_validate_json(interaction.output_text)
                agent_bullets = list(parsed.bullet_points)
            except Exception:
                pass

        summary = SubAgentSummary(
            status="SUCCESS",
            filepaths=saved_files,
            bullet_points=agent_bullets
            or [
                f"Implemented game in Antigravity sandbox (env={interaction.environment_id}).",
                f"Downloaded {len(saved_files)} generated file(s) to ./workspace/outputs/code_implementation/.",
            ],
        )
        return {
            "coding_summary": summary,
            "current_stage_file": saved_files[0],
            "status": summary.status,
            "answer": _format_coding_summary(summary),
        }

    except Exception as exc:
        summary = SubAgentSummary(
            status="FAILED",
            filepaths=[],
            bullet_points=[f"Antigravity coding stage failed: {exc}"],
        )
        return {
            "coding_summary": summary,
            "current_stage_file": state.get("current_stage_file", ""),
            "status": summary.status,
            "answer": _format_coding_summary(summary),
        }
