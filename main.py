"""Entry script for running 3G in either 'agentic' (orchestrator) or 'workflow' (StateGraph) mode."""

import argparse
import importlib
import os
import sys
from pathlib import Path


def parse_args():
    parser = argparse.ArgumentParser(description="Run 3G in agentic or workflow mode.")
    parser.add_argument(
        "prompt",
        nargs="?",
        help="Prompt to send (omit for interactive terminal loop).",
    )
    parser.add_argument(
        "-m",
        "--mode",
        choices=["agentic", "workflow"],
        help="Execution method: 'agentic' (orchestrator) or 'workflow' (sequential StateGraph).",
    )
    parser.add_argument(
        "--groq-api-key",
        help="Groq API key (overrides .env and GROQ_API_KEY environment variable).",
    )
    parser.add_argument(
        "--gemini-api-key",
        help="Gemini API key for Antigravity coding (overrides .env and GEMINI_API_KEY).",
    )
    parser.add_argument(
        "--langsmith-api-key",
        help="LangSmith API key for the sandboxed coding agent (overrides LANGSMITH_API_KEY).",
    )
    parser.add_argument(
        "--thread-id",
        default="orc_thread",
        help="Conversation thread ID for agentic mode (default: orc_thread).",
    )
    return parser.parse_args()


def clean_api_key(raw: str) -> str:
    key = raw.strip().strip("\"'").strip()
    if key.upper().startswith("GROQ_API_KEY="):
        key = key.split("=", 1)[1].strip().strip("\"'").strip()
    return "".join(ch for ch in key if ch.isprintable())


def mask_key(key: str) -> str:
    if len(key) <= 10:
        return f"{'*' * len(key)} (len={len(key)})"
    return f"{key[:6]}...{key[-4:]} (len={len(key)})"


def choose_mode(cli_mode: str | None) -> str:
    if cli_mode:
        return cli_mode
    if not sys.stdin.isatty():
        return "agentic"

    while True:
        choice = input("Select method [1: agentic, 2: workflow] (default: agentic): ").strip().lower()
        if choice in {"", "1", "agentic"}:
            return "agentic"
        if choice in {"2", "workflow"}:
            return "workflow"
        print("Invalid choice. Enter 1 ('agentic') or 2 ('workflow').")


def resolve_groq_key(cli_key: str | None) -> tuple[str, str]:
    if cli_key:
        cleaned = clean_api_key(cli_key)
        if cleaned:
            return cleaned, "--groq-api-key"

    env_key = clean_api_key(os.getenv("GROQ_API_KEY", ""))
    if env_key and env_key.startswith("gsk_"):
        return env_key, "GROQ_API_KEY env"

    if env_key and not env_key.startswith("gsk_"):
        print(
            f"[Warning] Ignoring non-Groq GROQ_API_KEY found in environment: {mask_key(env_key)}"
        )

    while True:
        entered = clean_api_key(input("Enter GROQ_API_KEY (gsk_...): "))
        if entered:
            return entered, "terminal input"
        print("API key cannot be empty.")


if __name__ == "__main__":
    # Preload git-ignored `.env` before resolving API keys
    env_file = Path(__file__).resolve().parent / ".env"
    if env_file.is_file():
        for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k, v = k.strip(), clean_api_key(v)
                if k and v and not os.getenv(k):
                    os.environ[k] = v

    args = parse_args()
    mode = choose_mode(args.mode)

    groq_key, key_source = resolve_groq_key(args.groq_api_key)
    os.environ["GROQ_API_KEY"] = groq_key
    print(f"[3G] Using GROQ_API_KEY: {mask_key(groq_key)} [source: {key_source}]")

    if args.gemini_api_key:
        os.environ["GEMINI_API_KEY"] = clean_api_key(args.gemini_api_key)
    elif mode == "workflow" and not clean_api_key(os.getenv("GEMINI_API_KEY", "")):
        os.environ["GEMINI_API_KEY"] = clean_api_key(input("Enter GEMINI_API_KEY: "))

    if args.langsmith_api_key:
        os.environ["LANGSMITH_API_KEY"] = clean_api_key(args.langsmith_api_key)

    if mode == "workflow":
        workflow = importlib.import_module("3g_workflow").workflow

        def send_prompt(prompt: str):
            result = workflow.invoke({"question": prompt})
            print(result["answer"])
            return result
    else:
        from three_g_agent import format_input, orc_agent

        def send_prompt(prompt: str):
            run_config = {"configurable": {"thread_id": args.thread_id}}
            response = orc_agent.invoke(format_input(prompt), run_config)
            print(response["messages"][-1].content)
            return response

    print(f"[3G] Running in '{mode}' mode.")
    if args.prompt:
        send_prompt(args.prompt)
    else:
        while True:
            try:
                user_prompt = input("\nPrompt (or 'quit' to exit): ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if user_prompt.lower() in {"quit", "exit"}:
                break
            if user_prompt:
                send_prompt(user_prompt)
