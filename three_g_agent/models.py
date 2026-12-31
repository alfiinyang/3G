"""System prompts, LLM initialization, and Groq tool-call retry middleware."""

import os
from pathlib import Path

from groq import BadRequestError
from langchain.agents.middleware import ModelRequest, ModelResponse, wrap_model_call
from langchain.chat_models import init_chat_model
from langchain_core.messages import SystemMessage

from .langtools import load_instruction_file

BASE_DIR = Path(__file__).resolve().parent.parent
INST_PATH = BASE_DIR / "instructions"


def load_dotenv_file(dotenv_path: Path | None = None) -> None:
    """Load `KEY=VALUE` pairs from the project's git-ignored `.env` file into `os.environ`."""
    env_file = dotenv_path or (BASE_DIR / ".env")
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'").strip()
        if key and value and not os.getenv(key):
            os.environ[key] = value


load_dotenv_file()


# 1. Load System Prompts
prompt_files = {
    "pedagogy_engineer": "PEDA-instructions.md",
    "learning_experience_engineer": "LX-instructions.md",
    "project_manager": "PM-instructions.md",
    "orchestrator": "orch_instruction.md",
}

prompts = {
    key: load_instruction_file(str(INST_PATH / filename))
    for key, filename in prompt_files.items()
}


# 2. Initialize Chat Models (resolved from .env, GROQ_API_KEY env var, or CLI flag)
_raw_groq_key = os.getenv("GROQ_API_KEY")
groq_api_key = _raw_groq_key.strip().strip("\"'") if _raw_groq_key else None

# Cap max_tokens safely below Groq's 8,000 TPM ceiling so input + max_tokens fits per call
coder_llm = init_chat_model(
    model="groq:openai/gpt-oss-120b",
    api_key=groq_api_key,
    temperature=0.1,
    max_tokens=3500,
    max_retries=6,
)

planner_llm = init_chat_model(
    model="groq:openai/gpt-oss-20b",
    api_key=groq_api_key,
    temperature=0.1,
    reasoning_effort="low",
    # max_tokens=16384,
    max_retries=6,
)

orc_llm = init_chat_model(
    model="groq:qwen/qwen3.8-27b",
    api_key=groq_api_key,
    temperature=0,
    reasoning_effort="low",
    max_retries=6,
)


# 3. Retry Middleware for Groq tool_use_failed Errors
@wrap_model_call
def retry_tool_use_failed(request: ModelRequest, handler) -> ModelResponse:
    max_retries = 3
    current_request = request

    for attempt in range(max_retries):
        try:
            return handler(current_request)
        except BadRequestError as e:
            if "tool_use_failed" not in str(e) or attempt == max_retries - 1:
                raise

            allowed_tools = [getattr(t, "name", str(t)) for t in current_request.tools]
            if not allowed_tools and current_request.response_format is not None:
                allowed_tools = ["SubAgentSummary"]

            print(
                f"[Retry Middleware] Caught tool_use_failed (attempt {attempt + 1}/{max_retries}); "
                f"retrying with allowed tools={allowed_tools}..."
            )

            allowed_hint = (
                f" You MUST call ONLY: {', '.join(allowed_tools)} (do NOT call any other tool name)."
                if allowed_tools
                else ""
            )
            nudge = SystemMessage(
                content=(
                    "FORMAT ERROR: Your previous tool call failed validation."
                    f"{allowed_hint} Output ONLY the valid tool call with zero introductory text."
                )
            )
            current_request = request.override(
                messages=[*current_request.messages, nudge]
            )
