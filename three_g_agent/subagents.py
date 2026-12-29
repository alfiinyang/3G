"""Sub-agent definitions and PM batched generation engine.

Architecture overview:
1. Pedagogy (`peda_agent`) & Learning Experience (`lx_agent`) use a deterministic
   sequential tool-handoff middleware (`make_tool_handoff_middleware`) so only one
   valid filesystem tool is exposed per step.
2. Product Manager (`generate_prd_batched`) implements the 3-pillar low-TPM batching
   paradigm (optimized for Groq's 8,000 TPM window on `openai/gpt-oss-120b`):
   - Pillar 1 (Prompt Caching): Byte-for-byte frozen `[system, user]` prefix across
     all batches (LX spec read directly on disk; zero bound tool schemas).
   - Pillar 2 (Assistant Prefill): Seamless token-stream continuation by passing the
     accumulated Markdown back as the trailing `assistant` message (`max_tokens=2200`).
   - Pillar 3 (Header-Driven TPM Pacing): Reads `x-ratelimit-remaining-tokens` and
     `x-ratelimit-reset-tokens` from Groq's raw HTTP headers and sleeps for the exact
     refill window before firing the next batch.
   (`pm_agent` is also retained for `MODE: REVISION` edit workflows.)
3. Coding DeepAgents (`coding_agent_rwlocal` and optional `coding_agent_rwsandbox`)
   remain unconstrained for iterative read/write/shell cycles.
"""

import os
import re
import time
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    LocalShellBackend,
    StateBackend,
)
from deepagents.backends.langsmith import LangSmithSandbox
from groq import APIStatusError, BadRequestError, Groq, RateLimitError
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
    groq_api_key,
    planner_llm,
    prompts,
    retry_tool_use_failed,
)


# ---------------------------------------------------------------------------
# 1. Sequential Tool-Handoff Middleware for Planning Sub-Agents
# ---------------------------------------------------------------------------
def make_tool_handoff_middleware(*, requires_read: bool):
    """Create a middleware that enforces deterministic, step-by-step tool handoffs.

    Inspects completed `ToolMessage` outputs from the current turn and narrows
    `request.tools` / `request.response_format` so only one valid tool is bound:

    - `NEW_ARTIFACT` mode:
        * `requires_read=False` (Pedagogy): `create_file` -> `SubAgentSummary`
        * `requires_read=True`  (LX):       `read_file` -> `create_file` -> `SubAgentSummary`
    - `REVISION` mode (all planning sub-agents):
        * `read_file` -> `edit_file` -> `SubAgentSummary`
    """

    @wrap_model_call
    def sequential_tool_handoff(request: ModelRequest, handler) -> ModelResponse:
        # Isolate messages from the latest HumanMessage onward so prior checkpointed
        # turns on the same thread_id do not pollute the current turn's step state.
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

        completed_tools = {m.name for m in tool_messages if not _is_tool_error(m)}
        read_errors = sum(
            1 for m in tool_messages if m.name == "read_file" and _is_tool_error(m)
        )
        write_errors = sum(
            1
            for m in tool_messages
            if m.name in {"create_file", "edit_file"} and _is_tool_error(m)
        )

        # Fail-safe exit after repeated errors so the agent never loops infinitely
        if read_errors >= 2 or write_errors >= 3:
            print("[Tool Handoff] Tool error threshold reached -> handing off to SubAgentSummary")
            return handler(request.override(tools=[], tool_choice="any"))

        is_revision = "MODE: REVISION" in latest_user_text.upper()
        needs_read = requires_read or is_revision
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

        # Step 2: Create or edit the Markdown artifact
        if write_tool_name not in completed_tools:
            print(f"[Tool Handoff] Step -> {write_tool_name}")
            instruction = (
                f"Execute all internal stages now and call `{write_tool_name}` with the "
                "COMPLETE, authoritative Markdown deliverable (set `overwrite=True` if "
                "replacing an existing file; never write placeholders or '...' / '…' stubs)."
            )
            return handler(
                request.override(
                    tools=_select_tool(write_tool_name),
                    system_message=_with_step_directive(write_tool_name, instruction),
                    response_format=None,
                    tool_choice=write_tool_name,
                )
            )

        # Step 3: Deliverable saved on disk -> expose ONLY SubAgentSummary to finish turn
        print("[Tool Handoff] Step -> SubAgentSummary")
        return handler(request.override(tools=[], tool_choice="any"))

    return sequential_tool_handoff


peda_tool_handoff = make_tool_handoff_middleware(requires_read=False)
staged_tool_handoff = make_tool_handoff_middleware(requires_read=True)


# ---------------------------------------------------------------------------
# 2. Batched PM PRD Engine (Frozen Prefix + Fixed 3-Batch ID Ledger + 8,000 TPM Pacing)
# ---------------------------------------------------------------------------
PM_MODEL_NAME = "openai/gpt-oss-120b"
# Per-batch output cap: ~2,500 frozen prefix + ~250 batch prompt/ID ledger + 2,000 output
# = ~4,750 max tokens per request (strictly flat and well below Groq's 8,000 TPM ceiling,
# even on a 0% LPU prompt-cache miss).
PM_BATCH_MAX_TOKENS = 2000
# Require at least 5,500 remaining TPM credits before firing the next ~4,750-token batch;
# otherwise sleep for Groq's reported `x-ratelimit-reset-tokens` refill window.
PM_MIN_REMAINING_TPM = 5500

# Fixed 3-batch partition of the 19 PRD sections so context never snowballs across turns
PM_SECTION_BATCHES: list[tuple[int, int, str, str]] = [
    (
        1,
        6,
        "SECTION_01 through SECTION_06 (Metadata, Executive Summary, Product Overview & Scope, "
        "Input Interpretation & Engineering Decisions, Functional Requirements FR-###, "
        "Game Mechanics & Interaction Specification INT-###)",
        "# SECTION_01: Document Metadata\n",
    ),
    (
        7,
        13,
        "SECTION_07 through SECTION_13 (Application State & Game Flow ST-###, UI/UX Requirements "
        "UI-### / EL-###, Content & Asset Catalogue AS-###, Data & Runtime Specification DATA-###, "
        "Technical Architecture TECH-###, Non-Functional Requirements NFR-###, Error Handling & Edge Cases EDGE-###)",
        "# SECTION_07: Application State and Game Flow (ST-###)\n",
    ),
    (
        14,
        19,
        "SECTION_14 through SECTION_19 (Acceptance Criteria AC-###, End-to-End Traceability Matrix, "
        "Dependencies/Risks/Constraints RISK-###, Assumptions & Open Questions ASM-### / Q-###, "
        "Scope & Compliance Review, PRD Quality-Control Summary)",
        "# SECTION_14: Acceptance Criteria and Verification Plan (AC-###)\n",
    ),
]

_PRD_ID_PREFIXES = (
    "SRC",
    "CAP",
    "FR",
    "INT",
    "ST",
    "UI",
    "EL",
    "AS",
    "DATA",
    "TECH",
    "NFR",
    "EDGE",
    "AC",
    "RISK",
    "ASM",
    "Q",
)


def _parse_groq_duration(raw: str | None, default: float = 0.0) -> float:
    """Parse Groq rate-limit reset header strings (e.g., '1m24.5s', '18.4s', '650ms') into seconds."""
    if not raw:
        return default
    value = raw.strip().lower()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass

    total_seconds = 0.0
    matched = False
    # Negative lookahead `(?!s)` prevents matching the 'm' inside 'ms' as minutes
    min_match = re.search(r"(\d+(?:\.\d+)?)m(?!s)", value)
    if min_match:
        total_seconds += float(min_match.group(1)) * 60.0
        matched = True
    ms_match = re.search(r"(\d+(?:\.\d+)?)ms", value)
    if ms_match:
        total_seconds += float(ms_match.group(1)) / 1000.0
        matched = True
    cleaned = re.sub(r"\d+(?:\.\d+)?ms", "", value)
    sec_only = re.search(r"(\d+(?:\.\d+)?)s", cleaned)
    if sec_only:
        total_seconds += float(sec_only.group(1))
        matched = True

    return total_seconds if matched else default


def _build_static_pm_system_prompt(raw_pm_prompt: str) -> str:
    """Build a static, tool-free system prompt from `PM-instructions.md` for cached batching.

    Replaces `[CAPABILITIES_AND_RESOURCES]` / `[TOOL_EXECUTION_RULES]` with direct raw-Markdown
    rules while keeping `[SYSTEM_DECLARATION]`, `[OPERATIONAL_BOUNDARIES]`, `[EXECUTION_PROTOCOL]`,
    and the 19-section schema intact. Keeping this string byte-for-byte constant ensures Groq's
    automatic KV Prompt Cache hits on every batch.
    """
    exec_idx = raw_pm_prompt.find("[EXECUTION_PROTOCOL]")
    cap_idx = raw_pm_prompt.find("[CAPABILITIES_AND_RESOURCES]")

    direct_output_rules = (
        "[OUTPUT_GENERATION_RULES]\n"
        "- Output ONLY raw Markdown for the requested PRD sections—no JSON, no tool calls, "
        "no outer code fences, and no conversational intro/outro.\n"
        "- NEVER abbreviate or collapse items with `...` or `…`; write every requirement, table, "
        "state transition, acceptance criterion, and traceability row completely.\n\n"
    )
    if cap_idx != -1 and exec_idx != -1 and cap_idx < exec_idx:
        return raw_pm_prompt[:cap_idx] + direct_output_rules + raw_pm_prompt[exec_idx:]
    return raw_pm_prompt + "\n\n" + direct_output_rules


def _extract_id_ledger(markdown_text: str, max_chars: int = 900) -> str:
    """Extract a compact (~150-200 token) ledger of IDs defined in prior PRD batches.

    Passing only defined identifiers (e.g. `FR: FR-001..FR-010`) instead of 4,000+ tokens
    of prior Markdown prose keeps every batch request flat at ~4,700 tokens (< 8,000 TPM)
    while preserving exact cross-section ID consistency for Section 15's Traceability Matrix.
    """
    if not markdown_text:
        return ""

    pattern = re.compile(r"\b(" + "|".join(_PRD_ID_PREFIXES) + r")[-‑](\d{2,4})\b")
    grouped: dict[str, list[str]] = {}
    seen: set[str] = set()

    for prefix, digits in pattern.findall(markdown_text):
        norm_id = f"{prefix}-{digits}"
        if norm_id not in seen:
            seen.add(norm_id)
            grouped.setdefault(prefix, []).append(norm_id)

    if not grouped:
        return ""

    lines = [f"- {prefix}: {', '.join(ids)}" for prefix, ids in grouped.items()]
    ledger = "\n".join(lines)
    return ledger[:max_chars]


def _pace_against_tpm_headers(
    headers,
    *,
    required_tokens: int = PM_MIN_REMAINING_TPM,
    fallback_sleep: float = 35.0,
) -> None:
    """Inspect Groq's `x-ratelimit-*` headers and sleep until the TPM bucket can fit the next call."""
    rem_raw = headers.get("x-ratelimit-remaining-tokens") if headers else None
    reset_raw = headers.get("x-ratelimit-reset-tokens") if headers else None
    limit_raw = headers.get("x-ratelimit-limit-tokens") if headers else None

    if rem_raw is None:
        print(f"[PM Batch TPM] Rate-limit headers unavailable; sleeping {fallback_sleep:.1f}s safely...")
        time.sleep(fallback_sleep)
        return

    try:
        remaining = int(float(rem_raw))
    except ValueError:
        time.sleep(fallback_sleep)
        return

    reset_secs = _parse_groq_duration(reset_raw, default=fallback_sleep)
    print(
        f"[PM Batch TPM] remaining={remaining}/{limit_raw or '8000'} tokens | "
        f"full_reset_in={reset_secs:.1f}s"
    )

    if remaining < required_tokens:
        # Sleep for the full reset countdown (+2s cushion) so the next batch enters a refilled bucket
        wait_secs = max(reset_secs + 2.0, 12.0)
        print(
            f"[PM Batch TPM] Remaining tokens ({remaining}) < required ({required_tokens}); "
            f"sleeping {wait_secs:.1f}s for TPM bucket refill..."
        )
        time.sleep(wait_secs)


def _highest_completed_section(markdown_text: str) -> int:
    """Return the highest `SECTION_XX` number present in `markdown_text` (0 if none)."""
    matches = re.findall(r"SECTION_(\d{1,2})\b", markdown_text)
    return max((int(m) for m in matches), default=0)


def extract_input_filepath(query: str) -> str | None:
    """Extract `INPUT_FILEPATH:` (or `FILEPATH:`) from an orchestrator/workflow dispatch string."""
    match = re.search(r"^(?:INPUT_FILEPATH|FILEPATH)\s*:\s*(.+)$", query, flags=re.MULTILINE)
    if match:
        return match.group(1).strip().strip("\"'")
    return None


def _invoke_pm_batch_call(client: Groq, messages: list[dict[str, str]]):
    """Send one bounded PM batch request (`max_tokens=2000`) with 429/413 TPM backoff & prefill fallback."""
    active_messages = list(messages)
    for rate_attempt in range(4):
        try:
            return client.chat.completions.with_raw_response.create(
                model=PM_MODEL_NAME,
                messages=active_messages,
                temperature=0.1,
                max_tokens=PM_BATCH_MAX_TOKENS,
            )
        except BadRequestError:
            # Fallback if an endpoint rejects a trailing assistant prefill message:
            # fold the prefill header into the trailing user instruction while keeping
            # `active_messages[0:2]` (the frozen prefix) byte-for-byte untouched!
            if active_messages and active_messages[-1]["role"] == "assistant":
                prefill_text = active_messages.pop()["content"]
                active_messages[-1] = {
                    "role": "user",
                    "content": (
                        active_messages[-1]["content"]
                        + f"\n\nBegin your output immediately with:\n{prefill_text}"
                    ),
                }
                continue
            raise
        except (RateLimitError, APIStatusError) as exc:
            is_tpm_error = isinstance(exc, RateLimitError) or (
                getattr(exc, "status_code", None) == 413
                and "tokens per minute" in str(exc).lower()
            )
            if not is_tpm_error or rate_attempt == 3:
                raise
            err_headers = exc.response.headers if getattr(exc, "response", None) is not None else {}
            retry_wait = _parse_groq_duration(
                err_headers.get("retry-after") or err_headers.get("x-ratelimit-reset-tokens"),
                default=35.0,
            )
            wait_secs = max(retry_wait + 2.0, 15.0)
            print(
                f"[PM Batch TPM] Rate limit hit ({exc.status_code}) -> sleeping {wait_secs:.1f}s "
                f"for TPM bucket refill (attempt {rate_attempt + 1}/4)..."
            )
            time.sleep(wait_secs)
    return None


def generate_prd_batched(lx_filepath: str, task_instruction: str = "") -> SubAgentSummary:
    """Generate the full 19-section PRD in 3 flat-budget batches under Groq's 8,000 TPM limit.

    How each batch stays strictly <= ~4,750 tokens (never snowballing past 8,000 TPM):
    1. **Frozen Prefix (Prompt Caching)**:
       `messages[0]` (static PM system prompt, ~950 tokens) and `messages[1]` (static LX spec,
       ~1,550 tokens) remain byte-for-byte identical across all 3 batches (~2,500 tokens total).
    2. **Fixed Section Partition + Compact ID Ledger + Assistant Prefill**:
       Instead of re-sending 2,000-6,000 tokens of prior PRD prose, each batch receives only
       a ~150-token ledger of IDs defined so far (`FR-001..`, `ST-010..`, etc.) plus a 1-line
       Assistant Prefill opening heading (`# SECTION_01:...`, `# SECTION_07:...`, `# SECTION_14:...`)
       and `max_tokens=2000`. If a batch ever hits `finish_reason == "length"` before its target
       end section, only the unfinished tail section (~300 tokens) is prefilled in a sub-step.
    3. **Live Header TPM Pacing (`PM_MIN_REMAINING_TPM = 5500`)**:
       Reads `x-ratelimit-remaining-tokens` and `x-ratelimit-reset-tokens` after EVERY call
       (including after the final batch, so `coding_local` also enters `gpt-oss-120b` with a
       refilled bucket!).
    """
    source_path = Path(lx_filepath).expanduser().resolve()
    if not source_path.is_file():
        return SubAgentSummary(
            status="NEEDS_CLARIFICATION",
            filepaths=[],
            bullet_points=[f"Source LX file not found at '{lx_filepath}'."],
            clarification_question=f"Please provide a valid existing LX specification filepath (got '{lx_filepath}').",
        )

    lx_markdown = source_path.read_text(encoding="utf-8", errors="replace").strip()
    if not lx_markdown:
        return SubAgentSummary(
            status="FAILED",
            filepaths=[],
            bullet_points=[f"Source LX file '{lx_filepath}' is empty."],
        )

    stem = source_path.stem.removesuffix("_lx").removesuffix("_lx_design")
    output_dir = BASE_DIR / "workspace" / "outputs" / "product_requirements"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{stem}_prd.md"
    rel_output_path = f"./{output_path.relative_to(BASE_DIR).as_posix()}"

    # Pillar 1: Byte-for-byte frozen prefix (indices 0 and 1 never change across batches)
    static_system_prompt = _build_static_pm_system_prompt(prompts["project_manager"])
    static_user_prompt = (
        "Source Learner-Experience (LX) Specification for the 19-section Software Engineering PRD:\n\n"
        "--- SOURCE LEARNER-EXPERIENCE SPECIFICATION ---\n"
        f"{lx_markdown}\n"
        "--- END SOURCE SPECIFICATION ---"
    )
    frozen_prefix = [
        {"role": "system", "content": static_system_prompt},
        {"role": "user", "content": static_user_prompt},
    ]

    client = Groq(api_key=groq_api_key, max_retries=1)
    completed_chunks: list[str] = []
    total_api_calls = 0
    last_headers = None

    for batch_idx, (start_sec, end_sec, scope_desc, prefill_heading) in enumerate(
        PM_SECTION_BATCHES, start=1
    ):
        assembled_so_far = "\n\n".join(completed_chunks)
        id_ledger = _extract_id_ledger(assembled_so_far)
        ledger_block = (
            f"\nPreviously defined IDs (reuse these exact IDs for consistency and traceability):\n{id_ledger}\n"
            if id_ledger
            else ""
        )

        batch_prompt = (
            f"Generate ONLY {scope_desc}.\n"
            f"Stop immediately after completing `SECTION_{end_sec:02d}` (do NOT start "
            f"`SECTION_{end_sec + 1:02d}`)."
            f"{ledger_block}"
        )

        # Pillar 2: 1-line Assistant Prefill forces immediate Markdown continuation with zero preamble
        batch_text = prefill_heading
        current_prefill = prefill_heading

        # Allow at most 1 sub-continuation if a 6-7 section group hits `max_tokens=2000`
        for sub_step in range(2):
            messages = [
                *frozen_prefix,
                {"role": "user", "content": batch_prompt},
                {"role": "assistant", "content": current_prefill},
            ]
            print(
                f"[PM Batch {batch_idx}/3{'' if sub_step == 0 else ' (cont.)'}] "
                f"Generating SECTION_{start_sec:02d}..SECTION_{end_sec:02d} "
                f"(max_tokens={PM_BATCH_MAX_TOKENS})..."
            )

            raw_response = _invoke_pm_batch_call(client, messages)
            if raw_response is None:
                break

            total_api_calls += 1
            last_headers = raw_response.headers
            completion = raw_response.parse()
            choice = completion.choices[0]
            chunk = choice.message.content or ""
            finish_reason = choice.finish_reason

            usage = completion.usage
            if usage is not None:
                details = getattr(usage, "prompt_tokens_details", None)
                cached = getattr(details, "cached_tokens", 0) if details else 0
                print(
                    f"[PM Batch {batch_idx}/3] finish_reason={finish_reason} | "
                    f"prompt_tokens={usage.prompt_tokens} (cached={cached}) | "
                    f"completion_tokens={usage.completion_tokens}"
                )

            # Deduplicate if the model echoed `current_prefill` at the beginning of `chunk`
            if chunk.lstrip().startswith(current_prefill.strip()):
                chunk = chunk.lstrip()[len(current_prefill.strip()) :].lstrip("\n")

            if sub_step == 0:
                batch_text = prefill_heading + chunk
            else:
                batch_text = batch_text + chunk

            # Trim accidental overflow if the model began `SECTION_{end_sec + 1}`
            overflow_match = re.search(
                rf"\n+#+\s*SECTION_0?{end_sec + 1}\b", batch_text
            )
            if overflow_match:
                batch_text = batch_text[: overflow_match.start()].rstrip()

            # Pillar 3: Pace against live TPM headers after EVERY API call
            _pace_against_tpm_headers(last_headers, required_tokens=PM_MIN_REMAINING_TPM)

            highest_in_batch = _highest_completed_section(batch_text)
            if finish_reason != "length" or highest_in_batch >= end_sec:
                break

            # Hit `finish_reason == "length"` before `end_sec`: trim to last newline and
            # prefill ONLY the tail (~400 chars) so the sub-step stays flat under 5,000 tokens!
            last_nl = batch_text.rfind("\n")
            if last_nl > 0:
                batch_text = batch_text[: last_nl + 1]
            tail_window = batch_text[-450:]
            batch_prompt = (
                f"Continue generating {scope_desc} from the exact trailing lines below through "
                f"`SECTION_{end_sec:02d}` (do NOT repeat earlier sections)."
                f"{ledger_block}"
            )
            current_prefill = tail_window

        completed_chunks.append(batch_text.strip())

    final_prd = "\n\n".join(chunk for chunk in completed_chunks if chunk).strip() + "\n"
    highest_final = _highest_completed_section(final_prd)
    if len(final_prd) < 500 or highest_final < 15:
        return SubAgentSummary(
            status="FAILED",
            filepaths=[],
            bullet_points=[
                f"Batched PRD generation stopped early at SECTION_{highest_final:02d} ({len(final_prd)} chars)."
            ],
        )

    output_path.write_text(final_prd, encoding="utf-8")
    print(f"Created '{output_path}' ({len(final_prd)} characters across {total_api_calls} TPM-paced calls).")
    return SubAgentSummary(
        status="SUCCESS",
        filepaths=[rel_output_path],
        bullet_points=[
            f"Generated complete {highest_final}-section PRD ({len(final_prd)} chars) across {total_api_calls} flat-TPM batch calls.",
            f"Saved PRD to {rel_output_path}.",
        ],
    )


# ---------------------------------------------------------------------------
# 3. Domain Planning Sub-Agents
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

# Product Manager LangChain agent (retained for `MODE: REVISION` targeted file edits;
# `MODE: NEW_ARTIFACT` routes through `generate_prd_batched` in `ask_pm_agent`)
pm_agent = create_agent(
    model=coder_llm,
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
# 4. Local Coding Deep Agent (directories are created lazily only when invoked)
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
# 5. Remote Sandboxed Coding Deep Agent (enabled when LANGSMITH_API_KEY is set)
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
