"""run_tests: lets the model run the project's own test command, with the user's approval each time.

The model never chooses the executable. The command comes from ``validation_commands`` in the
configuration or from ``detect_test_command``; the model may only append arguments that narrow the
run (a test file, a ``-k`` pattern). Arguments that would skip tests are refused, so a green result
means the tests really ran.
"""
import shlex
import shutil

from kido.tools.base import BaseTool
from kido.tools.buildlog import digest_evidence

# Arguments that make a test command pass without running the tests: text found anywhere in an
# argument, whole arguments, and an option followed by the value that empties the run.
SKIPPING_TEXT = ("skiptests", "maven.test.skip")
SKIPPING_ARGUMENTS = {"--no-run", "--collect-only", "--co", "--list", "--list-tests"}
SKIPPING_PAIRS = {("-x", "test"), ("--exclude-task", "test"), ("-run", "^$")}


def skipping_argument(args):
    """The argument that would stop the tests from running, if any."""
    for index, arg in enumerate(args):
        lowered = arg.lower()
        if any(text in lowered for text in SKIPPING_TEXT) or lowered in SKIPPING_ARGUMENTS:
            return arg
        if index + 1 < len(args) and (lowered, args[index + 1]) in SKIPPING_PAIRS:
            return f"{arg} {args[index + 1]}"
    return None


def resolve_test_command(configured, detected):
    """The first configured validation command (a string or an argument list), else the detected one."""
    command = configured[0] if configured else detected
    if isinstance(command, str):
        command = shlex.split(command)
    if not command:
        return None
    if not isinstance(command, list) or not all(isinstance(part, str) and part for part in command):
        raise ValueError("validation_commands entries must be a command string or a list of strings")
    return list(command)


class RunTestsTool(BaseTool):
    name = "run_tests"
    description = ("Run the project's test command to check your changes; the user approves each run. Pass args "
                   "(a list of strings) to narrow it, e.g. one test file or a test-name filter. Report the real result")
    parameters = {"type": "object", "properties": {"args": {"type": "array", "items": {"type": "string"}}}}

    def __init__(self, runner, command_source, known_paths=None):
        self.runner = runner
        # Read when the tool runs, so a changed configuration or a newly added manifest is picked up.
        self.command_source = command_source
        self.known_paths = known_paths

    def execute(self, args=None):
        if args is None:
            args = []
        if isinstance(args, str):
            args = shlex.split(args)
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            raise ValueError("args must be a list of strings")
        if any("\x00" in arg or "\n" in arg for arg in args):
            raise ValueError("args must not contain control characters")
        skipping = skipping_argument(args)
        if skipping:
            raise ValueError(f"'{skipping}' would skip the tests; run them, or narrow the run to specific tests")
        base = self.command_source()
        if not base:
            return {"status": "failed", "error": "No test command is configured or detected. Ask the user to set "
                                                 "validation_commands in .kido.toml"}
        # Popen without a shell does not search PATHEXT, so `npm` must become npm.cmd on Windows.
        executable = shutil.which(base[0])
        if executable is None:
            return {"status": "failed", "error": f"The test command '{base[0]}' was not found on PATH"}
        argv = [executable, *base[1:], *args]
        result = self.runner.run(argv)
        command = " ".join([base[0], *base[1:], *args])
        if result.get("status") == "rejected":
            return {"status": "rejected", "command": command,
                    "error": "The user declined to run the tests. Do not claim they passed"}
        output = "\n".join(part for part in (result.get("stdout", ""), result.get("stderr", "")) if part.strip())
        if "returncode" not in result or result.get("error"):
            return {"status": "failed", "command": command, "error": result.get("error", "The command did not run")}
        known = self.known_paths() if self.known_paths else None
        return {"status": "passed" if result["returncode"] == 0 else "tests_failed", "command": command,
                "returncode": result["returncode"], "output_truncated": result.get("output_truncated", False),
                "output": digest_evidence(output, known_paths=known) or "(no output)"}
