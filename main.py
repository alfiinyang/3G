"""Entry script for sending prompts to the pre-initialized 3G orchestrator."""

import argparse
import getpass
import os


def parse_args():
    parser = argparse.ArgumentParser(description="Run the 3G Multi-Agent Orchestrator.")
    parser.add_argument(
        "prompt",
        nargs="?",
        help="Prompt to send to the orchestrator (omit for interactive terminal loop).",
    )
    parser.add_argument(
        "--groq-api-key",
        help="Groq API key (overrides GROQ_API_KEY environment variable).",
    )
    parser.add_argument(
        "--langsmith-api-key",
        help="LangSmith API key for the sandboxed coding agent (overrides LANGSMITH_API_KEY).",
    )
    parser.add_argument(
        "--thread-id",
        default="orc_thread",
        help="Conversation thread ID (default: orc_thread).",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()

    if args.groq_api_key:
        os.environ["GROQ_API_KEY"] = args.groq_api_key
    elif not os.getenv("GROQ_API_KEY"):
        os.environ["GROQ_API_KEY"] = getpass.getpass("Enter GROQ_API_KEY: ").strip()

    if args.langsmith_api_key:
        os.environ["LANGSMITH_API_KEY"] = args.langsmith_api_key

    from three_g_agent import format_input, orc_agent

    def send_prompt(prompt: str, thread_id: str = args.thread_id):
        run_config = {"configurable": {"thread_id": thread_id}}
        response = orc_agent.invoke(format_input(prompt), run_config)
        print(response["messages"][-1].content)
        return response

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
