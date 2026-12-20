import os
import argparse
import json
import sys
import time
import shlex
from pathlib import Path

import httpx

from rich.console import Console
from rich.markdown import Markdown
from rich.syntax import Syntax

from kido.agent.engine import KidoAgent
from kido.config import MODEL_NAME, MAX_AGENT_STEPS
from kido.agent.workflow import detect_test_command
from kido.configuration import load_config
from kido.sessions import SessionStore
try:
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import WordCompleter
    from prompt_toolkit.history import FileHistory
    from prompt_toolkit.key_binding import KeyBindings
except ImportError:
    PromptSession = None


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
    elif event == "retry":
        console.print(f"[yellow]Model request failed ({data['reason']}); retry {data['attempt']}/{data['of']} "
                      f"in {data['wait']}s[/yellow]")
    elif event == "model_chunk":
        console.print(f"[dim]Generating… {data['characters']} chars received[/dim]", end="\r")


def main():
    if sys.argv[1:2] == ["bench"]:
        from kido.bench.runner import main as bench_main
        sys.exit(bench_main(sys.argv[2:]))
    parser = argparse.ArgumentParser(description="Kido local coding agent")
    parser.add_argument(
        "--workspace", default=".", help="Path to the project workspace"
    )
    parser.add_argument("--version", action="version", version="kido 0.6.0")
    parser.add_argument("--model", help="Select local model")
    parser.add_argument("--resume", help="Resume a session ID")
    parser.add_argument("--mode", choices=("ask", "explore", "plan", "agent"), default="agent")
    parser.add_argument("command", nargs="?", choices=("doctor", "serve", "bench"),
                        help="doctor, serve, or bench (see kido bench --help)")
    parser.add_argument("--host", default=os.getenv("KIDO_HOST", "127.0.0.1"),
                        help="Address for kido serve (env KIDO_HOST; use 0.0.0.0 in a container, :: for IPv6)")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT") or os.getenv("KIDO_PORT") or 8765),
                        help="Port for kido serve (env PORT, as set by Railway and similar platforms, or KIDO_PORT)")
    args = parser.parse_args()
    if args.command == "serve":
        from kido.server.app import serve
        serve(args.host, args.port)
        return
    workspace = Path(args.workspace).resolve()
    if not workspace.is_dir():
        parser.error("Workspace must be a directory")

    def approve_change(operation, path, diff):
        console.print(f"\nProposed {operation}: {path}", style="bold")
        console.print(Syntax(diff or "(no textual changes)", "diff", theme="ansi_dark"))
        choice = console.input("Approve? [y]es / [n]o / [s]ession: ").strip().lower()
        return "approve" if choice in {"y", "yes"} else "session" if choice in {"s", "session"} else "reject"

    def approve_command(argv):
        console.print(f"\nCommand: {argv!r}", style="bold")
        return console.input("Run this command? [y/N] ").strip().lower() in {"y", "yes"}

    def approve_shell_command(command):
        console.print("\nShell command:", style="bold")
        console.print(Syntax(command, "bash", theme="ansi_dark"))
        return console.input("Run it in the workspace? [y/N] ").strip().lower() in {"y", "yes"}

    from kido.tools.executors import HostExecutor
    config = load_config(workspace)
    agent = KidoAgent(root=workspace, permission_prompt=approve_change, mode=args.mode, model=args.model,
                      command_prompt=approve_command,
                      command_executor=HostExecutor(workspace, approve_shell_command))
    sessions = SessionStore(config.get("session_persistence", True))
    session_id = args.resume or sessions.create()
    if args.resume:
        try: agent.history = sessions.load(args.resume)
        except KeyError: parser.error("Session ID not found")
    if args.command == "doctor":
        provider_check = agent.provider.detect()
        console.print_json(data={"provider":type(agent.provider).__name__,"model":getattr(agent.provider,"model",None),"runtime":provider_check,"workspace_access":workspace.is_dir(),"config":config,"dependencies":{"httpx":True,"rich":True}})
        agent.close(); sessions.close(); return

    key_bindings = KeyBindings() if PromptSession else None
    if key_bindings:
        @key_bindings.add("escape", "enter")
        def _submit_multiline(event): event.current_buffer.validate_and_handle()
    prompt_session = PromptSession(completer=WordCompleter(["/help", "/clear", "/tools", "/index", "/reindex", "/repo", "/context", "/git", "/plan", "/tasks", "/mode", "/run", "/test", "/resume", "/cancel", "/sessions", "/session-name", "/session-delete", "/session-export", "/exit"], sentence=True), history=FileHistory(str(Path.home()/".kido_history")), multiline=True, key_bindings=key_bindings) if PromptSession else None

    console.print(
        _center_banner(STARTUP_BANNER), style="bold cyan", justify="left",
        markup=False, highlight=False, no_wrap=True, overflow="crop",
    )
    console.print("[bold cyan]Local Agentic Coding Assistant[/bold cyan]", justify="center")
    console.print(f"Model: {getattr(agent.provider, 'model', MODEL_NAME)}", justify="center")
    console.print("v0.6.0", justify="center")
    console.print(f"Workspace: {workspace}", justify="center", markup=False)
    console.print("Mode: Read-only tools, approved edits and approved test runs", justify="center")
    console.print("[dim]/help /clear /tools /index /reindex /repo /context /git /exit[/dim]")

    while True:

        try:

            prompt = (prompt_session.prompt("\nYou > ") if prompt_session else console.input("\n[bold cyan]You > [/bold cyan]")).strip()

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

            if prompt in {"/index", "/reindex"}:
                result = agent.registry.index.index(force=prompt == "/reindex")
                console.print(f"Indexed {result['files']} files ({result['indexed']} updated, {result['deleted']} removed) in {result['seconds']}s")
                continue
            if prompt == "/repo":
                console.print_json(data=agent.registry.index.map())
                continue
            if prompt == "/context":
                query = console.input("Query: ")
                console.print(agent.registry.context.retrieve(query) or "No matching context")
                continue
            if prompt == "/git":
                command = console.input("Git view [status/diff/log/show/branch]: ").strip().lower() or "status"
                if command not in {"status", "diff", "log", "show", "branch"}:
                    console.print("Unknown Git view")
                    continue
                result = agent.registry.execute(f"git_{command}")
                console.print(result.get("result", result.get("error")), markup=False)
                continue
            if prompt == "/plan":
                descriptions = console.input("Plan steps separated by |: ").split("|")
                console.print_json(data=agent.registry.tasks.plan([x.strip() for x in descriptions if x.strip()]))
                continue
            if prompt == "/tasks":
                console.print_json(data=agent.registry.tasks.list())
                continue
            if prompt == "/sessions":
                console.print(sessions.list()); continue
            if prompt.startswith("/session-name "):
                name=prompt[len("/session-name "):].strip()
                sessions.db.execute("UPDATE sessions SET name=? WHERE id=?",(name,session_id)); sessions.db.commit()
                console.print("Session named"); continue
            if prompt.startswith("/session-delete "):
                sessions.delete(prompt.split(maxsplit=1)[1]); console.print("Session deleted"); continue
            if prompt == "/session-export":
                target=workspace/"kido-session.json"
                target.write_text(json.dumps(agent.history,indent=2),encoding="utf-8")
                console.print(f"Exported {target}"); continue
            if prompt == "/mode":
                console.print("Modes: ask, explore, plan, agent")
                agent.mode = console.input("Mode: ").strip().lower()
                if agent.mode not in {"ask", "explore", "plan", "agent"}: agent.mode="ask"
                continue
            if prompt == "/run":
                planned=agent.registry.tasks.list()
                pending=[t for t in planned if t["status"] in {"pending","running"}]
                if pending:
                    console.print_json(data=pending)
                    if console.input("Approve this task plan? [y/N] ").strip().lower() not in {"y","yes"}:
                        for task in pending: agent.registry.tasks.set(task["id"],"blocked","Plan rejected by user")
                        continue
                    validation=config.get("validation_commands",[]) or detect_test_command(workspace)
                    if not validation:
                        console.print("No validation command configured or detected")
                        continue
                    def implement_task(task):
                        console.print(f"Implementing task {task['id']}: {task['description']}")
                        return agent.run(task["description"],callback=handle_event)
                    def correct_failure(failure):
                        answer=agent.run("Validation failed. Inspect this evidence and propose a fix if appropriate.\n"+json.dumps(failure),callback=handle_event)
                        console.print(Markdown(answer)); return True
                    console.print_json(data=agent.registry.workflow.run_plan([t["id"] for t in pending],implement_task,validation,correct_failure))
                else:
                    command = console.input("Command (argument syntax): ").strip()
                    console.print_json(data=agent.registry.command_runner.run(shlex.split(command)))
                continue
            if prompt == "/test":
                configured = config.get("validation_commands", [])
                command = configured[0] if configured else detect_test_command(workspace)
                if command:
                    task=agent.registry.tasks.plan(["Run detected validation command"])[0]
                    def propose_correction(failure):
                        evidence=json.dumps(failure,ensure_ascii=False)
                        console.print("Validation failed; asking the model to inspect the reported failure.")
                        answer=agent.run("Validation failed. Use the exact evidence below to investigate and, if useful, propose a corrective patch. Do not claim tests passed unless rerun results show success.\n"+evidence,callback=handle_event)
                        console.print(Markdown(answer))
                        return True
                    console.print_json(data=agent.registry.workflow.execute_validation(task["id"],command,correction=propose_correction))
                else:
                    console.print("No test framework detected")
                continue
            if prompt == "/resume":
                console.print_json(data=agent.registry.tasks.resume_safe(agent.registry.workspace))
                continue
            if prompt == "/cancel":
                agent.cancel()
                console.print("Cancellation requested")
                continue

            if prompt == "/help":
                console.print(
                    "/help  - Show commands\n"
                    "/clear - Clear conversation\n"
                    "/tools - List available tools\n"
                    "/diff  - Show pending changes\n"
                    "/changes - Show change history\n"
                    "/undo  - Roll back the last change\n"
                    "/permissions - Show session permissions\n"
                    "/exit  - Exit Kido"
                )
                continue

            if prompt == "/diff":
                for change in agent.registry.changes.pending.values():
                    console.print(Syntax(change[-1] or "(empty diff)", "diff"))
                continue
            if prompt == "/changes":
                console.print(f"Pending: {len(agent.registry.changes.pending)}; applied: {len(agent.registry.changes.history)}")
                continue
            if prompt == "/permissions":
                console.print(f"Approve for session: {agent.registry.permissions.session_approved}")
                continue
            if prompt == "/undo":
                console.print(agent.registry.changes.undo())
                continue

            console.print()
            if agent.mode == "plan":
                prompt = "Create a concise implementation plan only. Do not modify files. Request any needed repository tools. User request: " + prompt
            elif agent.mode == "explore":
                prompt = "Investigate the repository read-only. Do not propose file modifications. User request: " + prompt
            started=time.perf_counter()
            response = agent.run(prompt, callback=handle_event)
            sessions.save(session_id, agent.history)
            console.print(f"[dim]Response time: {time.perf_counter()-started:.2f}s[/dim]")

            console.print("\n[bold cyan]Kido[/bold cyan]")
            console.print(Markdown(response))

        except httpx.HTTPError as error:
            console.print(f"Model error: {error}", style="red", markup=False)

        except KeyboardInterrupt:
            console.print("\n[yellow]Interrupted[/yellow]")

        except EOFError:
            break

    console.print("\nSession terminated.")
    agent.close(); sessions.close()


if __name__ == "__main__":
    main()
