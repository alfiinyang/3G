# 3G — Game-Based Learning Multi-Agent Generator

`3G` implements the multi-agent architecture from `3ggg_remote_environment.ipynb` in three flat modules using the exact same variables and functions.

## Repository Structure

```text
├── instructions/               # System prompts
│   ├── orch_instruction.md
│   ├── PEDA-instructions.md
│   ├── LX-instructions.md
│   └── PM-instructions.md
├── lc_tools/
│   └── langtools.py            # TOOLS, format_input, load_instruction_file, SubAgentSummary
├── skills/                     # Preserved skill reference files
├── three_g_agent/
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

Set `GROQ_API_KEY` (and optionally `LANGSMITH_API_KEY` for `coding_agent_rwsandbox`), or store `groq_api_key` / `langsmith_key` in Google Colab secrets.

## Usage

Run directly as a script:

```bash
# Single prompt
python main.py "I want to make a fruits game for kids aged 5-7 about nutrition."

# Interactive multi-turn prompt loop
python main.py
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
