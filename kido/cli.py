import argparse
import json
from pathlib import Path

import httpx

from rich.console import Console
from rich.markdown import Markdown

from kido.agent.engine import KidoAgent
from kido.config import MODEL_NAME, MAX_AGENT_STEPS


console = Console()

STARTUP_BANNER = """    @@@@@@     @@@@@@@@@   @@@@@  @@@@@@@@@@@@@@@@@@@@@  @@@@@@@@@@@@@@@@@@@@@
   @@@@@@ @@@@@@@@@       @@@@@  @@@@@@          @@@@@  @@@@@          @@@@@@
  @@@@@@@@@@@@@@         @@@@@  @@@@@           @@@@@ @@@@@@          @@@@@@
 @@@@@@    @@@@@@       @@@@@  @@@@@           @@@@@ @@@@@@          @@@@@@
@@@@@@       @@@@@@   @@@@@@  @@@@@@@@@@@@@@@@@@@@   @@@@@@@@@@@@@@@@@@@@"""


def _center_banner(banner: str) -> str:
    lines = banner.splitlines()
    block_width = max(map(len, lines), default=0)
    padding = " " * max(0, (console.width - block_width) // 2)
    return "\n".join(padding + line for line in lines)


def handle_event(event, data):
    if event == "step":
        console.print(f"[dim]Step {data['step']}/{MAX_AGENT_STEPS}[/dim]")
    elif event == "tool_call":
        arguments = json.dumps(data["arguments"])
        console.print("Tool:", style="cyan", end=" ")
        console.print(f"{data['tool']}({arguments})", markup=False)
    elif event == "tool_result":
        if data["success"]:
            console.print("[green]Tool completed[/green]")
        else:
            console.print("[red]Tool failed[/red]")
    elif event == "error":
        console.print(f"Agent error: {data['message']}", style="red", markup=False)


def main():
    parser = argparse.ArgumentParser(description="Kido local coding agent")
    parser.add_argument(
        "--workspace", default=".", help="Path to the project workspace"
    )
    args = parser.parse_args()
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        parser.error("Workspace must be a directory")

    agent = KidoAgent(root=workspace)

    console.print(
        _center_banner(STARTUP_BANNER), style="bold cyan", justify="left",
        markup=False, highlight=False, no_wrap=True, overflow="crop",
    )
    console.print("[bold cyan]Local Agentic Coding Assistant[/bold cyan]", justify="center")
    console.print(f"Model: {MODEL_NAME}", justify="center")
    console.print("v0.3.0", justify="center")
    console.print(f"Workspace: {workspace}", justify="center", markup=False)
    console.print("Mode: Read-only", justify="center")
    console.print("[dim]/help  /clear  /tools  /exit[/dim]")

    while True:

        try:

            prompt = console.input(
                "\n[bold cyan]You > [/bold cyan]"
            ).strip()

            if prompt.lower() in ["exit", "quit", "/exit"]:
                break

            if not prompt:
                continue

            if prompt == "/clear":
                agent.reset()
                console.print("[green]Conversation cleared[/green]")
                continue

            if prompt == "/tools":
                for tool in agent.registry.tools.values():
                    console.print(f"{tool.name}: {tool.description}", markup=False)
                continue

            if prompt == "/help":
                console.print(
                    "/help  - Show commands\n"
                    "/clear - Clear conversation\n"
                    "/tools - List available tools\n"
                    "/exit  - Exit Kido"
                )
                continue

            console.print()
            response = agent.run(prompt, callback=handle_event)

            console.print("\n[bold cyan]Kido[/bold cyan]")
            console.print(Markdown(response))

        except httpx.HTTPError as error:
            console.print(f"Model error: {error}", style="red", markup=False)

        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted[/yellow]")

        except EOFError:
            break

    console.print("\nSession terminated.")
