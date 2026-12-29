# 3G — Game-Based Learning (GBL) Multi-Agent Generator

`3G` transforms a raw educational game idea into a validated pedagogical plan, learner-experience specification, 19-section software engineering PRD, and playable game implementation using **LangChain**, **LangGraph**, **DeepAgents**, and **Groq**.

It supports two execution paradigms selectable from `main.py`:
- **Agentic Mode (`--mode agentic`)** — Conversational parent Orchestrator agent that classifies intent, delegates on demand, handles clarifications/revisions, and synthesizes results.
- **Workflow Mode (`--mode workflow`)** — Deterministic sequential LangGraph `StateGraph` pipeline with an upfront query rewriter and stage-verified file handoffs.

---

## Architecture Diagrams

### 1. Workflow Mode (`3g_workflow.py`)
```text
User Request
     │
     ▼
[ rewrite ]        planner_llm (gpt-oss-20b) ──► Simplifies query + assigns isolated run_id
     │
     ▼
[ pedagogy ]       peda_agent  (gpt-oss-20b) ──► ./workspace/outputs/pedagogical_design/<name>.md
     │             Tool Handoff: create_file ──► SubAgentSummary
     ▼
[ lx ]             lx_agent    (gpt-oss-20b) ──► ./workspace/outputs/learner_experience_design/<name>.md
     │             Tool Handoff: read_file ──► create_file ──► SubAgentSummary
     ▼
[ pm ]             generate_prd_batched (gpt-oss-120b) ──► ./workspace/outputs/product_requirements/<name>_prd.md
     │             3 Flat-TPM Batches (01-06, 07-13, 14-19) + Frozen Prefix Cache + ID Ledger + Header Pacing
     ▼
[ coding_local ]   coding_agent_rwlocal (gpt-oss-120b, DeepAgent)
     │             Reads /workspace/<name>_prd.md ──► Builds game code in /src/
     ▼
[ summary ]        Outputs: "coding_local is complete."
```

### 2. Agentic Mode (`three_g_agent/orchestrator.py`)
```text
User ◄──► orc_agent (groq:qwen/qwen3.8-27b, InMemorySaver)
             ├── ask_pedagogical_agent    ──► peda_agent
             ├── ask_lx_agent             ──► lx_agent
             ├── ask_pm_agent             ──► generate_prd_batched (NEW_ARTIFACT) / pm_agent (REVISION)
             ├── ask_coding_agent_local   ──► coding_agent_rwlocal (CompositeBackend: /workspace/ & /src/)
             └── ask_coding_agent_sandbox ──► coding_agent_rwsandbox (LangSmithSandbox, optional)
```

---

## Key Architectural Mechanisms

### 1. Role-Tiered Models (`three_g_agent/models.py`)
| Variable | Model | Role | Key Settings |
| :--- | :--- | :--- | :--- |
| `orc_llm` | `groq:qwen/qwen3.8-27b` | Conversational Orchestrator | `temperature=0`, `reasoning_effort="low"` |
| `planner_llm` | `groq:openai/gpt-oss-20b` | Query Rewriter, Pedagogy, LX | `temperature=0.1`, `reasoning_effort="low"` |
| `coder_llm` | `groq:openai/gpt-oss-120b` | PM Revisions & Coding DeepAgents | `temperature=0.1`, `max_tokens=3500` (fits `< 8k TPM`) |

All LangChain agents wrap model calls with `retry_tool_use_failed`, which catches Groq `400 tool_use_failed` validation errors and retries with an explicit nudge listing the exact permitted tool name(s).

### 2. Deterministic Sequential Tool-Handoff Middleware (`three_g_agent/subagents.py`)
Instead of exposing all 6 filesystem tools plus `SubAgentSummary` simultaneously—which allows smaller models to skip file creation or terminate prematurely—`make_tool_handoff_middleware()` inspects completed `ToolMessage` results **within the current user turn** and pins one valid tool at a time via `request.override(tools=..., response_format=..., tool_choice=...)`:
- **Pedagogy (`NEW_ARTIFACT`)**: `create_file` → `SubAgentSummary`
- **Learning Experience (`NEW_ARTIFACT`)**: `read_file` → `create_file` → `SubAgentSummary`
- **Any Planner (`MODE: REVISION`)**: `read_file` → `edit_file` → `SubAgentSummary`
- **Advancement & Fail-Safe Guards**:
  - Only advances when a tool output has no `status="error"`, `"Error:"`, or `"Error "` prefix (and non-empty `read_file` content).
  - `create_file` and `append_file` validate content via `_validate_markdown_content()` to reject `< 100`-char stubs and trailing `...` / `…` truncations.
  - Unlocks `SubAgentSummary` automatically after repeated tool errors so an agent never loops infinitely.

### 3. Low-TPM Batched PRD Engine (`generate_prd_batched` in `three_g_agent/subagents.py`)
Generating a 19-section software engineering PRD (`SECTION_01`–`SECTION_19` with 16 cross-referenced ID namespaces) inside a single JSON tool argument exceeds free/base-tier **8,000 TPM** limits. `ask_pm_agent` handles `NEW_ARTIFACT` generation with a 3-pillar batched engine on `openai/gpt-oss-120b`:
1. **Frozen-Prefix Prompt Caching**: Reads the source LX `.md` file directly on disk in Python (saving a `read_file` LLM turn) and keeps `messages[0]` (static PM system prompt) and `messages[1]` (static LX spec) **byte-for-byte identical** across all batches with zero bound tool schemas so Groq's KV Prompt Cache hits on Batch 2+.
2. **Fixed 3-Batch Partition + Compact ID Ledger + Assistant Prefill**:
   - Splits generation into 3 fixed groups: `SECTION_01..06`, `SECTION_07..13`, and `SECTION_14..19` (`max_tokens=2000` per call).
   - Rather than re-sending 2,000–6,000 tokens of accumulated Markdown prose (which would snowball past 8,000 tokens by Batch 3), `_extract_id_ledger()` extracts a `<= 900`-char (~200-token) ledger of defined IDs (`SRC-###`, `FR-###`, `ST-###`, `UI-###`, etc.) for `SECTION_15` traceability, paired with a 1-line Assistant Prefill opening heading (`# SECTION_01:...`, `# SECTION_07:...`, `# SECTION_14:...`).
   - Every request stays **flat at ~4,700 max tokens** (`~2,500 prefix + ~200 ledger + ≤2,000 output < 8,000 TPM`), even on a 0% cache miss.
3. **Header-Driven TPM Pacing**: Uses Groq's `with_raw_response` client to read `x-ratelimit-remaining-tokens` and `x-ratelimit-reset-tokens` after every batch (including after Batch 3 before `coding_local` starts on `gpt-oss-120b`), sleeping for the exact bucket refill duration whenever remaining tokens drop below `5,500`, with automatic `retry-after` backoff on HTTP `429`/`413`.

### 4. Coding DeepAgents (`three_g_agent/subagents.py`)
- **Local (`coding_agent_rwlocal`)**: Built with `create_deep_agent`, `TodoListMiddleware`, and `CompositeBackend` routing `/workspace/` (`FilesystemBackend`) and `/src/` (`LocalShellBackend`) under `./workspace/outputs/code_implementation/`. Directories are created lazily only when `ask_coding_agent_local` is invoked.
- **Sandboxed (`coding_agent_rwsandbox`)**: Provisioned automatically when `LANGSMITH_API_KEY` is set, equipping `LangSmithSandbox` with `fetch_file` and `push_file` host-sync tools.

---

## Repository Structure

```text
├── instructions/               # ANIR system prompts for orchestrator & domain sub-agents
│   ├── orch_instruction.md
│   ├── PEDA-instructions.md
│   ├── LX-instructions.md
│   └── PM-instructions.md
├── skills/                     # Preserved domain skill reference definitions
├── three_g_agent/
│   ├── __init__.py             # Package exports
│   ├── langtools.py            # Filesystem tools (TOOLS), format_input, load_instruction_file, SubAgentSummary
│   ├── models.py               # System prompt loading, LLM initialization, retry_tool_use_failed
│   ├── subagents.py            # Tool-handoff middleware, generate_prd_batched, planning & coding sub-agents
│   └── orchestrator.py         # RPM-throttled ask_* tool wrappers, orc_agent, print_agent_values
├── 3g_workflow.py              # Sequential LangGraph StateGraph (rewrite -> pedagogy -> lx -> pm -> coding_local -> summary)
├── main.py                     # Unified CLI / interactive runner supporting both 'agentic' and 'workflow' modes
└── requirements.txt            # Python dependencies
```

---

## Setup & Usage

```bash
pip install -r requirements.txt
```

### Run via `main.py` (Agentic or Workflow Mode)
Pass `--groq-api-key` on the command line, set `GROQ_API_KEY` in your shell, or enter it interactively when prompted:

```bash
# Deterministic sequential StateGraph workflow
python main.py --mode workflow --groq-api-key gsk_... "I want to make a fruits game for kids aged 5-7 about nutrition."

# Conversational orchestrator agent
python main.py --mode agentic --groq-api-key gsk_... "I want to make a fruits game for kids aged 5-7 about nutrition."

# Interactive mode (prompts you to select 1: agentic or 2: workflow, then starts a prompt loop)
python main.py
```

### Run `3g_workflow.py` Directly

```bash
python 3g_workflow.py --groq-api-key gsk_... "I want to make a fruits game for kids aged 5-7 about nutrition."
```

### Python Import Usage

```python
from three_g_agent import orc_agent, format_input, print_agent_values

config = {"configurable": {"thread_id": "orc_session_1"}}
response = orc_agent.invoke(
    format_input("I want to make a fruits game for kids aged 5-7 about nutrition."),
    config,
)
print_agent_values(orc_agent, config)
```
