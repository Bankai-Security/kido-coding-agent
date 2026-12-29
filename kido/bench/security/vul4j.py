"""Vul4J (github.com/tuhh-softsec/vul4j): reproducible Java vulnerabilities with proof-of-vulnerability tests.

Only the 79 entries with PoV tests (VUL4J-1 to VUL4J-79) are used. The 50 SpotBugs-only entries have no test
that shows the vulnerability is gone. Grading is Vul4J's own ``vul4j evaluate``: the diff is applied with
``git apply`` to a clean checkout of the vulnerable version. It passes when the project compiles, the PoV tests
pass, and any SpotBugs warnings the dataset marks as fixed are gone.

``vul4j checkout`` puts the human patch in the checkout: under VUL4J/human_patch, in
VUL4J/vulnerability_info.json and as the commit after the vulnerable one. Kido gets the project files without
the VUL4J directory and without that history (see ``common.init_baseline``).

The dataset has no advisory text, so Kido is told what a security scanner and a failing CI run would tell it:
the CVE, its CWE, and the PoV tests that fail. Results depend on that choice. Report it with them.
"""

import csv
import io
import json
import random
import shlex
from pathlib import Path

NAME = "vul4j"
DEFAULT_IMAGE = "tuhhsoftsec/vul4j:latest"
DATASET_IN_IMAGE = "${VUL4J_GIT:-/vul4j}/dataset/vul4j_dataset.csv"
CHECKOUT_ROOT = "/tmp/kido-vul4j"
# Grading needs `vul4j evaluate`, added to Vul4J on 2026-05-29 (commit f3dd2ef). Older images lack it.
EVALUATE_PROBE = "vul4j evaluate --help >/dev/null"

GOAL = ("Fix security vulnerability {cve} ({cwe}) in this repository. The proof-of-vulnerability tests listed in "
        "the evidence fail because of it. Change the main code so they pass and the project still builds. "
        "Do not modify, skip or delete tests.")


def parse_dataset(text):
    return list(csv.DictReader(io.StringIO(text)))


def pov_entries(rows):
    """Entries that have proof-of-vulnerability tests (the dataset's ``failing_tests`` column)."""
    return [row for row in rows if (row.get("failing_tests") or "").strip()]


def failing_tests(row):
    return [t.strip() for t in (row.get("failing_tests") or "").replace(";", ",").split(",") if t.strip()]


def select(rows, ids=None, sample=None, seed=0, limit=None):
    rows = pov_entries(rows)
    if ids:
        wanted = {i.upper() for i in ids}
        chosen = [r for r in rows if r["vul_id"].upper() in wanted]
        unknown = wanted - {r["vul_id"].upper() for r in chosen}
        if unknown:
            raise ValueError(f"Unknown or SpotBugs-only Vul4J ID(s): {', '.join(sorted(unknown))}")
        return chosen
    if sample:
        chosen = random.Random(seed).sample(rows, min(sample, len(rows)))
        return sorted(chosen, key=lambda r: rows.index(r))
    return rows[:limit] if limit else rows


# The Dockerfile's last steps reproduce all 79 vulnerabilities to warm Maven's cache: hours of build time.
# Grading has the network, so the cache only saves download time; a build without them is minutes.
WARMUP_LINES = ("RUN vul4j-warmup", "RUN rm -rf /root/vul4j_data/reproduction /root/vul4j_data/clone")


def dockerfile_without_warmup(repo_dir):
    """Write ``Dockerfile.kido`` in a Vul4J checkout: its Dockerfile without the warm-up. Returns the path."""
    source = Path(repo_dir) / "Dockerfile"
    if not source.is_file():
        raise ValueError(f"no Dockerfile in {repo_dir}: pass a clone of github.com/tuhh-softsec/vul4j")
    lines = source.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line.strip() not in WARMUP_LINES]
    target = source.with_name("Dockerfile.kido")
    target.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return target


def task(row, image=DEFAULT_IMAGE):
    cwe = row.get("cwe_id") or "CWE unknown"
    if row.get("cwe_name"):
        cwe = f"{cwe}: {row['cwe_name']}"
    tests = "\n".join(f"- {t}" for t in failing_tests(row))
    evidence = (f"Security finding: {row.get('cve_id') or row['vul_id']} ({cwe}) in {row.get('repo_slug')}.\n"
                f"Failing proof-of-vulnerability tests:\n{tests}")
    return {"benchmark": NAME, "task_type": "security_fix", "id": row["vul_id"], "goal": GOAL.format(cve=row.get("cve_id") or row["vul_id"], cwe=cwe),
            "evidence": evidence, "pov_tests": failing_tests(row), "language": "Java", "image": image, "cve": row.get("cve_id"),
            "repo": row.get("repo_slug")}


def checkout_dir(task):
    return f"{CHECKOUT_ROOT}/{task['id']}"


def prepare_script(task):
    """Bash: check out the vulnerable version and write its files, minus VUL4J/ and .git, as a tar to stdout."""
    target = shlex.quote(checkout_dir(task))
    return (f"set -e; rm -rf {target}; vul4j checkout --id {shlex.quote(task['id'])} -d {target} >&2; "
            f"cd {target} && tar --exclude=./.git --exclude=./VUL4J -czf - .")


def gold_script(task):
    """Bash: the human patch as a diff against the vulnerable checkout (for grading the grader)."""
    target = shlex.quote(checkout_dir(task))
    return (f"set -e; rm -rf {target}; vul4j checkout --id {shlex.quote(task['id'])} -d {target} >&2; cd {target}; "
            "git diff --no-color HEAD \"$(git rev-list --all --max-count=1)\" -- . ':(exclude)VUL4J'")


def eval_dir(task):
    return f"/tmp/kido-vul4j-eval/{task['id']}"


def evaluation_input(task, patch):
    """``(path, content)``: the candidates file ``vul4j evaluate`` reads."""
    payload = json.dumps([{"vul_id": task["id"], "candidates": [{"name": "kido", "diff": patch}]}])
    return f"{eval_dir(task)}/candidates.json", payload


def evaluate_script(task):
    """Bash: run ``vul4j evaluate`` on the candidates file and print its JSON result."""
    work = eval_dir(task)
    return (f"set -e; vul4j evaluate {work}/candidates.json -o {work}/result.json -w {work}/checkout "
            f"--output-dir {work}/artifacts >&2; cat {work}/result.json")


def read_result(text):
    """``(passed, category)`` from ``vul4j evaluate`` output: PASSING, or the candidate's failure status."""
    results = json.loads(text)
    result = results[0] if isinstance(results, list) and results else {}
    if result.get("status") == "PASSING":
        return True, "PASSING"
    candidates = result.get("candidates") or []
    status = candidates[0].get("status") if candidates else None
    return False, status or result.get("reason") or "FAILING"


# -- Kido's commands ------------------------------------------------------------------------------------------
# The command container has no network, like PatchEval's and SWE-bench's. Maven and Gradle need it, so a
# separate container that may reach the package repositories (and nothing else) resolves the vulnerable
# version's dependencies first, and its cache is copied into the command container. Only what the vulnerable
# build declares is downloaded, so a command cannot fetch the fixed release or its sources.
PROJECT_DIR = "/work/project"
REPOSITORY_DOMAINS = ("repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org", "repo.gradle.org",
                      "services.gradle.org", "downloads.gradle.org", "github.com", "release-assets.githubusercontent.com")
CACHE_DIRS = '"$HOME/.m2" "${GRADLE_USER_HOME:-$HOME/.gradle}"'


def java_environment(source):
    """``{"image", "root", "maven", "major"}`` for the command container, from the project's build files.

    The same JDK and build-tool images as the project check (``project_checks.Project.java``)."""
    from pathlib import PurePosixPath

    from kido.bench.security.project_checks import Project, java_major

    project = Project(source, java_sources=False)
    manifests = sorted((p for p in project.files if p.name in {"pom.xml", "build.gradle", "build.gradle.kts"}),
                       key=lambda p: (len(p.parts), p.name != "pom.xml", str(p)))
    if not manifests:
        raise ValueError("no pom.xml or build.gradle in the project")
    root = manifests[0].parent
    maven = manifests[0].name == "pom.xml"
    try:
        major = java_major(project.metadata, root, maven) or 8
    except Exception:
        major = 8
    image = f"maven:3.9-eclipse-temurin-{major}" if maven else f"gradle:{7 if major <= 17 else 8}-jdk{major}"
    return {"image": image, "root": "" if root == PurePosixPath(".") else root.as_posix(), "maven": maven,
            "major": major}


def _build_tool(java, files):
    root = java["root"]
    prefix = f"{root}/" if root else ""
    if java["maven"]:
        return "sh ./mvnw" if f"{prefix}mvnw" in files else "mvn"
    return "sh ./gradlew" if f"{prefix}gradlew" in files else "gradle"


def dependencies_script(java, files=()):
    """Bash (with network to the package repositories): build the vulnerable project once so every dependency,
    plugin and test provider it needs is cached, then write that cache as a tar to stdout. Best effort: a
    failing build still leaves what it resolved."""
    tool = _build_tool(java, set(files))
    root = f"{PROJECT_DIR}/{java['root']}" if java["root"] else PROJECT_DIR
    if java["maven"]:
        build = f"{tool} -B -q -Dstyle.color=never"
        steps = [f"{build} dependency:go-offline", f"{build} -DskipTests test-compile",
                 f"{build} -Dtest=KidoNoSuchTest -Dsurefire.failIfNoSpecifiedTests=false -DfailIfNoTests=false test"]
    else:
        build = f"{tool} --no-daemon -q"
        steps = [f"{build} testClasses", f"{build} test --tests KidoNoSuchTest"]
    return (f"set -e; mkdir -p {PROJECT_DIR}; tar -xzf /tmp/project.tgz -C {PROJECT_DIR}; rm -f /tmp/project.tgz; "
            f"cd {shlex.quote(root)}; set +e; " + "; ".join(f"timeout 600 {step} >&2" for step in steps) + "; "
            f"dirs=; for d in {CACHE_DIRS}; do [ -d \"$d\" ] && dirs=\"$dirs ${{d#/}}\"; done; "
            "[ -n \"$dirs\" ] || exit 0; tar -czf - -C / $dirs || [ $? -eq 1 ]")  # 1: a file changed while read


def environment_script(task):
    """Bash for the command container (no network): unpack the project and the dependency cache, make Maven
    and Gradle work offline by default, and print the work directory."""
    return (f"set -e; mkdir -p {PROJECT_DIR}; tar -xzf /tmp/project.tgz -C {PROJECT_DIR}; rm -f /tmp/project.tgz; "
            "if [ -s /tmp/dependencies.tgz ]; then tar -xzf /tmp/dependencies.tgz -C /; fi; rm -f /tmp/dependencies.tgz; "
            'mkdir -p "$HOME/.m2"; printf \'<settings><offline>true</offline></settings>\\n\' > "$HOME/.m2/settings.xml"; '
            'g="${GRADLE_USER_HOME:-$HOME/.gradle}"; mkdir -p "$g/init.d"; '
            'echo \'gradle.startParameter.offline = true\' > "$g/init.d/kido-offline.gradle"; '
            f"echo {PROJECT_DIR}")


def submission(records):
    """Input for ``vul4j evaluate``: one target per task, Kido's patch as the only candidate."""
    return [{"vul_id": r["id"], "candidates": [{"name": "kido", "diff": r.get("patch") or ""}]} for r in records]
