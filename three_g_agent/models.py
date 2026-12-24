"""System prompts, LLM initialization, and Groq tool-call retry middleware."""

import os
from pathlib import Path

from groq import BadRequestError
from langchain.agents.middleware import ModelRequest, ModelResponse, wrap_model_call
from langchain.chat_models import init_chat_model
from langchain_core.messages import SystemMessage

from lc_tools.langtools import load_instruction_file

BASE_DIR = Path(__file__).resolve().parent.parent
INST_PATH = BASE_DIR / "instructions"


def get_secret(env_name: str, colab_name: str) -> str | None:
    """Fetch API key from environment variables, falling back to Google Colab userdata."""
    val = os.getenv(env_name)
    if val:
        return val
    try:
        from google.colab import userdata  # type: ignore

        return userdata.get(colab_name)
    except Exception:
        return None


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


# 2. Initialize Chat Models
groq_api_key = get_secret("GROQ_API_KEY", "groq_api_key")

coder_llm = init_chat_model(
    model="groq:openai/gpt-oss-120b",
    api_key=groq_api_key,
    temperature=0.1,
    max_retries=6,
)

planner_llm = init_chat_model(
    model="groq:openai/gpt-oss-20b",
    api_key=groq_api_key,
    temperature=0.1,
    reasoning_effort="low",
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

            nudge = SystemMessage(
                content=(
                    "FORMAT ERROR: Your previous tool call failed schema validation. "
                    "Output ONLY the tool call with zero introductory text before it."
                )
            )
            current_request = request.override(
                messages=[*request.messages, nudge]
            )
