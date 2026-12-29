"""Lessons for a benchmark run, from an earlier run on other tasks (``--lessons-from DIR``).

SWE-bench repeats repositories (django, sympy, ...), and PatchEval has several CVEs in some projects, so what
Kido learned about a repository on one task (how its tests run, what the environment lacks, where fixes went)
can help on another. To keep scores meaningful:

- lessons come only from a finished earlier run whose tasks do not overlap this run's: a run that shares a task
  with its lesson source is refused, so no task is solved with notes from itself;
- a lesson is Kido's own record of its run (``result.lesson``): commands, paths, function names and outcomes.
  Reference fixes, hidden tests and grading logs never go into one;
- a lesson from another repository is used only for the same vulnerability class, stripped of its commands,
  which say nothing about this repository.
"""

import json
import re
from pathlib import Path

PER_TASK = 3
PER_CLASS = 2


def load(run_dir):
    """``[record]`` with a lesson from ``run_dir/results.jsonl``, newest last."""
    path = Path(run_dir) / "results.jsonl"
    if not path.is_file():
        raise ValueError(f"{path} does not exist: --lessons-from takes the directory of an earlier run")
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and isinstance(record.get("lesson"), dict) and not record.get("control"):
            records.append(record)
    return records


def _classes(task):
    return {c.upper() for c in re.findall(r"\bCWE-\d+\b", f"{task.get('goal', '')}\n{task.get('evidence', '')}", re.I)}


def _rank(record):
    lesson = record["lesson"]
    return (bool(record.get("passed")), bool(lesson.get("proven")), lesson.get("outcome") == "completed")


def attach(tasks, records):
    """Give each task the lessons for it: same repository first, else same vulnerability class.

    Refuses (ValueError) when a lesson comes from one of ``tasks``. Returns how many tasks got lessons."""
    ids = {t["id"] for t in tasks}
    overlap = sorted(ids & {r.get("id") for r in records})
    if overlap:
        raise ValueError(f"--lessons-from shares {len(overlap)} task(s) with this run ({', '.join(overlap[:5])}"
                         f"{', ...' if len(overlap) > 5 else ''}): lessons must come from other tasks, or the "
                         "scores measure memory, not skill")
    by_repo, by_class = {}, {}
    for record in sorted(records, key=_rank, reverse=True):
        if record.get("repo"):
            by_repo.setdefault(record["repo"], []).append(record["lesson"])
        for name in record["lesson"].get("classes") or []:
            by_class.setdefault(name.upper(), []).append((record.get("repo"), record["lesson"]))
    given = 0
    for task in tasks:
        lessons = list(by_repo.get(task.get("repo"), []))[:PER_TASK]
        if not lessons:
            for name in sorted(_classes(task)):
                for repo, lesson in by_class.get(name, []):
                    if repo != task.get("repo") and len(lessons) < PER_CLASS:
                        lessons.append({**lesson, "commands_that_worked": [], "unavailable": [],
                                        "task": f"(another project) {lesson.get('task', '')}"})
        if lessons:
            task["lessons"] = lessons
            given += 1
    return given
