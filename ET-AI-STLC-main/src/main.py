"""
Currently a test entry point to validate the agents' behavior.
"""

from dotenv import load_dotenv

load_dotenv()

from src.observability import configure_observability
configure_observability()

from pathlib import Path
from andromeda import AIMessage, HumanMessage
import getpass

from src.agents.factory import create_supervisor
from src.agents.streaming import supervisor_events, run_with_responsive_loop

linux_user = getpass.getuser()
async def main():
    load_dotenv()
    tmp_path = Path(f"/home/{linux_user}/ET-AI-STLC/tmp")

    supervisor = create_supervisor(tmp_path)

    messages = [
        # HumanMessage(content="Check if executor agent is reachable."),
    ]
    while True:
        input_message = input("Enter a message: ")
        messages.append(HumanMessage(content=input_message))
        event = None
        curr_agent = None
        # Inputs: 1. Message that users type in a chat interface
        # 2. Work item triggered by the configured integration -> Current focus.
        async for event in supervisor_events(supervisor, messages):
            # print("Event: ", event)
            if event.get('agent') != curr_agent and event.get('agent'):
                curr_agent = event.get('agent')
                print(f"\n{curr_agent}: ")
            if event.get('type') == 'reasoning_chunk' and event.get('content'):
                print(event.get('content'), end="", flush=True)
            if event.get('type') == 'response_chunk' and event.get('content'):
                print(event.get('content'), end="", flush=True)
            elif event.get('type') == 'response_end' and event.get('content'):
                # break
                # print("response_end")
                try:
                    messages.append(AIMessage(content=event.get('content')))
                except Exception:
                    pass  # empty response
            elif event.get('type') == 'tool_call':
                print(f"\nUsing {event.get('raw', {}).get('name')}")
                print(event.get('raw', {}).get('input'))
                print()
            elif event.get('type') == 'tool_result':
                print(f"\nTool {event.get('raw', {}).get('name')} finished")
                print(event.get('raw', {}).get('output'))

        print("\n\n")
        # break
if __name__ == "__main__":
    run_with_responsive_loop(main())
