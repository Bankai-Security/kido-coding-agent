import httpx

from rich.console import Console
from rich.markdown import Markdown

from kido.agent.engine import KidoAgent
from kido.config import MODEL_NAME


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


def main():

    agent = KidoAgent()

    console.print(
        _center_banner(STARTUP_BANNER), style="bold cyan", justify="left",
        markup=False, highlight=False, no_wrap=True, overflow="crop",
    )
    console.print("[bold cyan]Local Agentic Coding Assistant[/bold cyan]", justify="center")
    console.print(f"Model: {MODEL_NAME}", justify="center")

    while True:

        try:

            prompt = console.input(
                "\n[bold cyan]> [/bold cyan]"
            ).strip()

            if prompt.lower() in ["exit", "quit"]:
                break

            if not prompt:
                continue

            with console.status("Kido is thinking..."):
                response = agent.run(prompt)

            console.print("\n[bold cyan]Kido[/bold cyan]")
            console.print(Markdown(response))

        except httpx.HTTPError as error:
            console.print(f"[red]Model error: {error}[/red]")

        except (KeyboardInterrupt, EOFError):
            break

    console.print("\nSession terminated.")
