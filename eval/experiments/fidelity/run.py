"""Run converted templates on Wayline and collect the results, one run at a time.

Runs on lambda1 (needs kubectl and the venv). For each template folder made by convert() (out/<graph>/<run name>/) and each repetition:

1. Apply template.yml, so `wayline runs` lists the runs too.
2. Start a run (ODAG) from it, the way `wayline run` does.
3. Wait until it succeeds or fails, and until every task has its SDK times.
4. Save runs/<odag>/status.json and runs/<odag>/logs.txt.
5. Delete the run and wait for its pods to go (Wayline does not clean up when profiling is off).
6. Analyze it: runs/<odag>/actual.json and gantt.png.

Each run adds one line to out/run-log.csv.

Usage (from fidelity/): python run.py out/smoke-diamond/heft-c8-sleep-a5faff [more folders] [--reps 20] [--shuffle SEED]

--shuffle runs all (template, repetition) pairs in a random order, so slow drifts on the shared machines do not line up with one template.
"""

import argparse
import csv
from datetime import datetime, timezone
import json
import logging
import pathlib
import random
import subprocess
import time
from typing import Any

import yaml

from analyze import analyze

thisdir = pathlib.Path(__file__).resolve().parent
LOG_PATH = thisdir / "out" / "run-log.csv"
POLL_SECONDS = 2
SDK_TIMES_GRACE = 30  # seconds to wait after success for the last task's SDK times
DELETE_TIMEOUT = 120


def kubectl(*args: str, stdin: str | None = None) -> str:
    """Run kubectl.

    Args:
        *args (str): kubectl's arguments.
        stdin (str | None, optional): Input to pass. Defaults to None.

    Returns:
        str: kubectl's output.

    Raises:
        RuntimeError: If kubectl fails.
    """
    result = subprocess.run(
        ["kubectl", *args], input=stdin, capture_output=True, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


def unfinished_runs(namespace: str) -> list[str]:
    """Get the runs that are not done.

    CPU admission counts tasks across all runs, so a measurement is only clean when nothing else is running.

    Args:
        namespace (str): The namespace.

    Returns:
        list[str]: Names of runs that have not succeeded or failed.
    """
    odags = json.loads(kubectl("get", "odag", "-n", namespace, "-o", "json"))["items"]
    return [
        odag["metadata"]["name"]
        for odag in odags
        if odag.get("status", {}).get("phase") not in ("Succeeded", "Failed")
    ]


def start_run(template: dict[str, Any]) -> str:
    """Create an ODAG from the template, as `wayline run` does.

    Args:
        template (dict[str, Any]): The template.

    Returns:
        str: The new run's name.
    """
    name = template["metadata"]["name"]
    template_only = ("profiling", "defaults", "retention", "description")
    odag = {
        "apiVersion": "wl.io/v1",
        "kind": "ODAG",
        "metadata": {
            "generateName": f"{name}-run-",
            "namespace": template["metadata"]["namespace"],
            "labels": {"wl.io/template": name},
        },
        "spec": {k: v for k, v in template["spec"].items() if k not in template_only},
    }
    return kubectl(
        "create", "-f", "-", "-o", "jsonpath={.metadata.name}", stdin=json.dumps(odag)
    )


def wait_for(name: str, namespace: str, n_tasks: int, timeout: float) -> dict[str, Any]:
    """Poll a run until it is done.

    "Succeeded" can arrive before the status worker has written the last task's SDK times, so after success it waits (up to SDK_TIMES_GRACE) for those too.

    Args:
        name (str): The run.
        namespace (str): The namespace.
        n_tasks (int): The run's number of tasks.
        timeout (float): Seconds to wait before giving up.

    Returns:
        dict[str, Any]: The run's last status; its phase shows whether it finished.
    """
    deadline = time.monotonic() + timeout
    succeeded_at = None
    while True:
        status = json.loads(kubectl("get", "odag", name, "-n", namespace, "-o", "json"))
        phase = status.get("status", {}).get("phase")
        if phase == "Failed":
            return status
        if phase == "Succeeded":
            tasks = status["status"].get("tasks", [])
            if len(tasks) == n_tasks and all("taskCloseTime" in t for t in tasks):
                return status
            succeeded_at = succeeded_at or time.monotonic()
            if time.monotonic() - succeeded_at > SDK_TIMES_GRACE:
                return status
        if time.monotonic() > deadline:
            return status
        time.sleep(POLL_SECONDS)


def save_logs(name: str, namespace: str, path: pathlib.Path) -> None:
    """Save every task's log (the [fidelity] lines), each line prefixed with its pod.

    Args:
        name (str): The run.
        namespace (str): The namespace.
        path (pathlib.Path): Where to save them.
    """
    try:
        logs = kubectl(
            "logs",
            "-n",
            namespace,
            "-l",
            f"wl-odag={name}",
            "--all-containers",
            "--prefix",
            "--tail=-1",
        )
    except RuntimeError as e:
        logs = f"could not read logs: {e}\n"
    path.write_text(logs)


def delete_run(name: str, namespace: str) -> None:
    """Delete a run and wait for its pods to go. Its data goes with it.

    Args:
        name (str): The run.
        namespace (str): The namespace.
    """
    kubectl("delete", "odag", name, "-n", namespace, "--wait=true")
    deadline = time.monotonic() + DELETE_TIMEOUT
    selector = f"wl-odag={name}"
    while kubectl("get", "pods", "-n", namespace, "-l", selector, "-o", "name").strip():
        if time.monotonic() > deadline:
            logging.warning("pods of %s still present after %d s", name, DELETE_TIMEOUT)
            return
        time.sleep(POLL_SECONDS)


def log_row(row: dict[str, Any]) -> None:
    """Append one run to out/run-log.csv, writing the header first if it is new.

    Args:
        row (dict[str, Any]): The run's line.
    """
    new = not LOG_PATH.exists()
    with LOG_PATH.open("a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(row))
        if new:
            writer.writeheader()
        writer.writerow(row)


def run_one(templatedir: pathlib.Path, rep: int, seed: int | None) -> None:
    """Run one template once, save the run, clean up, and analyze it.

    Args:
        templatedir (pathlib.Path): out/<graph>/<run name>/.
        rep (int): The repetition number, for the log.
        seed (int | None): The shuffle seed, for the log.

    Raises:
        SystemExit: If another run is still active in the namespace.
    """
    template = yaml.safe_load(templatedir.joinpath("template.yml").read_text())
    namespace = template["metadata"]["namespace"]
    predicted = json.loads(templatedir.joinpath("prediction.json").read_text())[
        "makespan"
    ]

    busy = unfinished_runs(namespace)
    if busy:
        raise SystemExit(
            f"runs still active in {namespace}: {busy}. Runs must go one at a time; "
            "wait for them or delete them, then start again."
        )

    kubectl("apply", "-f", str(templatedir / "template.yml"))
    name = start_run(template)
    logging.info("%s: started (predicted %.3f s)", name, predicted)
    try:
        status = wait_for(
            name,
            namespace,
            len(template["spec"]["tasks"]),
            timeout=120 + 10 * predicted,
        )
    except KeyboardInterrupt:
        logging.error(
            "stopped: %s is still in the cluster; save and delete it by hand", name
        )
        raise

    phase = status.get("status", {}).get("phase") or "Pending"
    if phase not in ("Succeeded", "Failed"):
        phase = f"TimedOut ({phase})"

    rundir = templatedir / "runs" / name
    rundir.mkdir(parents=True, exist_ok=True)
    rundir.joinpath("status.json").write_text(json.dumps(status, indent=2) + "\n")
    save_logs(name, namespace, rundir / "logs.txt")
    delete_run(name, namespace)

    makespan: float | str = ""
    if phase == "Succeeded":
        try:
            analyze(rundir / "status.json")
            makespan = json.loads(rundir.joinpath("actual.json").read_text())[
                "makespan"
            ]
        except Exception as e:  # keep going: status.json is saved, analyze can be rerun
            logging.error("analyze failed for %s: %s", name, e)
    else:
        logging.warning("%s: %s; status and logs saved in %s", name, phase, rundir)

    log_row(
        {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "template": template["metadata"]["name"],
            "rep": rep,
            "run": name,
            "phase": phase,
            "predicted": predicted,
            "makespan": makespan,
            "shuffle_seed": "" if seed is None else seed,
        }
    )


def run_all(
    templatedirs: list[pathlib.Path], reps: int = 1, shuffle: int | None = None
) -> None:
    """Run every template reps times, one run at a time.

    Args:
        templatedirs (list[pathlib.Path]): Template folders, out/<graph>/<run name>/.
        reps (int, optional): Runs per template. Defaults to 1.
        shuffle (int | None, optional): Seed to run all (template, rep) pairs in a random order. Defaults to None (in order).
    """
    jobs = [(d, rep) for d in templatedirs for rep in range(1, reps + 1)]
    if shuffle is not None:
        random.Random(shuffle).shuffle(jobs)
    for i, (templatedir, rep) in enumerate(jobs, 1):
        logging.info(
            "[%d/%d] %s rep %d",
            i,
            len(jobs),
            templatedir.relative_to(thisdir / "out"),
            rep,
        )
        run_one(templatedir, rep, shuffle)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(
        description="Run converted templates on Wayline, one at a time."
    )
    parser.add_argument(
        "templates",
        nargs="+",
        type=pathlib.Path,
        help="template folders (out/<graph>/<run name>)",
    )
    parser.add_argument("--reps", type=int, default=1, help="runs per template")
    parser.add_argument(
        "--shuffle",
        type=int,
        metavar="SEED",
        help="run all (template, rep) pairs in a random order from this seed",
    )
    args = parser.parse_args()
    run_all([d.resolve() for d in args.templates], args.reps, args.shuffle)


if __name__ == "__main__":
    main()
