# 3G — Game-Based Learning Multi-Agent Generator

`3G` implements the multi-agent architecture from `3ggg_remote_environment.ipynb` in three flat modules using the exact same variables and functions.

## Repository Structure

```text
├── instructions/               # System prompts
│   ├── orch_instruction.md
│   ├── PEDA-instructions.md
│   ├── LX-instructions.md
│   └── PM-instructions.md
├── skills/                     # Preserved skill reference files
├── three_g_agent/
│   ├── langtools.py            # TOOLS, format_input, load_instruction_file, SubAgentSummary
│   ├── models.py               # Pre-initialized prompts, coder_llm, planner_llm, orc_llm, retry_tool_use_failed
│   ├── subagents.py            # Pre-initialized peda_agent, lx_agent, pm_agent, coding_agent_rwlocal, coding_agent_rwsandbox
│   ├── orchestrator.py         # Pre-initialized ask_* tools, orc_tools, orc_agent, print_agent_values
│   └── __init__.py             # Top-level exports
├── main.py                     # Script entry point for sending prompts
└── requirements.txt
```

## Setup

```bash
pip install -r requirements.txt
```

## Usage

Pass your API key directly from the terminal (or set `GROQ_API_KEY` / `LANGSMITH_API_KEY` in your shell; if omitted, `main.py` prompts for `GROQ_API_KEY` in the terminal):

```bash
# Choose via flag (--mode agentic | --mode workflow)
python main.py --mode agentic --groq-api-key gsk_... "I want to make a fruits game for kids aged 5-7 about nutrition."
python main.py --mode workflow --groq-api-key gsk_... "I want to make a fruits game for kids aged 5-7 about nutrition."

# Or omit --mode to be prompted interactively to select agentic vs workflow
python main.py --groq-api-key gsk_...
```

Or import the pre-initialized `orc_agent` directly (identical to the notebook):

```python
from three_g_agent import orc_agent, format_input, print_agent_values

config = {"configurable": {"thread_id": "orc_test_thread"}}
response = orc_agent.invoke(
    format_input("I want to make a fruits game for kids aged 5-7 about nutrition."),
    config,
)
print_agent_values(orc_agent, config)
```
