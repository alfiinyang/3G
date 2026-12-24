"""Entry script for sending prompts to the pre-initialized 3G orchestrator."""

import sys

from lc_tools.langtools import format_input
from three_g_agent import orc_agent, print_agent_values

config = {"configurable": {"thread_id": "orc_thread"}}


def send_prompt(prompt: str, thread_id: str = "orc_thread"):
    run_config = {"configurable": {"thread_id": thread_id}}
    response = orc_agent.invoke(format_input(prompt), run_config)
    print(response["messages"][-1].content)
    return response


if __name__ == "__main__":
    if len(sys.argv) > 1:
        send_prompt(" ".join(sys.argv[1:]))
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
