"""Wayline run -> actual.json and a Gantt chart, next to SAGA's prediction.

Input: a run's saved status (kubectl get odag <run> -n wl-runs -o json), stored as out/<graph>/<run name>/runs/<odag name>/status.json. run.py saves it and calls analyze() itself. Writes, in that folder:

- actual.json: the same shape as prediction.json, from Wayline's measured times
- gantt.png: SAGA's predicted schedule above Wayline's actual one

Times come from the SDK (taskStartTime and taskCloseTime, sub-millisecond), and time 0 is the first task's start, to match SAGA's time 0. status.makespan is not used: it is whole seconds and starts at the first pod.

Usage: python analyze.py out/<graph>/<run name>/runs/<odag name>/status.json [...]
"""

import argparse
from datetime import datetime
import json
import logging
import pathlib
from typing import Any

import matplotlib

matplotlib.use("Agg")  # write image files; no window
from matplotlib.axes import Axes
from matplotlib.figure import Figure
from matplotlib.patches import Patch
import matplotlib.pyplot as plt

# Task-type colors: a validated categorical palette (colorblind-safe for adjacent pairs), assigned in fixed order. Types past the eighth share OTHER_COLOR.
TYPE_COLORS = [
    "#2a78d6",  # blue
    "#eb6834",  # orange
    "#1baf7a",  # aqua
    "#eda100",  # yellow
    "#e87ba4",  # magenta
    "#008300",  # green
    "#6250d6",  # violet
    "#e34948",  # red
]
OTHER_COLOR = "#9b9a96"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
GRID = "#e4e3df"
SURFACE = "#ffffff"
LABEL_SIZE = 8  # points

Row = tuple[str, int]  # (machine, core or slot number)
Bar = tuple[str, float, float]  # (task, start, end)


def parse_time(timestamp: str) -> float:
    """Convert an RFC 3339 timestamp to Unix seconds.

    Args:
        timestamp (str): e.g. "2026-11-05T06:38:58.09465146Z".

    Returns:
        float: Unix seconds.
    """
    return datetime.fromisoformat(timestamp).timestamp()


def actual_from_status(status: dict[str, Any]) -> dict[str, Any]:
    """Get Wayline's measured schedule, in the same shape as prediction.json.

    Wayline only knows which machine ran a task, not which core, so "node" is the machine here (in prediction.json it is SAGA's core).

    Args:
        status (dict[str, Any]): The run's saved status.

    Returns:
        dict[str, Any]: Makespan (first task start to last task close), makespan from the ODAG's start, time 0, and each task's node, machine, start, end and SDK phase times.

    Raises:
        ValueError: If the run did not succeed, or a task has no SDK times.
    """
    if status["status"].get("phase") != "Succeeded":
        raise ValueError(f"{status['metadata']['name']} did not succeed")
    tasks = status["status"]["tasks"]
    missing = [
        t["name"] for t in tasks if "taskStartTime" not in t or "taskCloseTime" not in t
    ]
    if missing:
        raise ValueError(f"no SDK timestamps for tasks {missing}")

    starts = {t["name"]: parse_time(t["taskStartTime"]) for t in tasks}
    closes = {t["name"]: parse_time(t["taskCloseTime"]) for t in tasks}
    t0 = min(starts.values())
    first = min(tasks, key=lambda t: starts[t["name"]])
    odag_start = parse_time(status["status"]["startTime"])

    return {
        "run": status["metadata"]["name"],
        "makespan": max(closes.values()) - t0,
        "makespan_from_odag_start": max(closes.values()) - odag_start,
        "t0": first["taskStartTime"],
        "tasks": {
            t["name"]: {
                "node": t["node"],
                "machine": t["node"],
                "start": starts[t["name"]] - t0,
                "end": closes[t["name"]] - t0,
                "input_read": t.get("inputReadSeconds"),
                "compute": t.get("computeSeconds"),
                "handoff": t.get("handoffSeconds"),
            }
            for t in sorted(tasks, key=lambda t: (starts[t["name"]], t["name"]))
        },
    }


def task_type(name: str) -> str:
    """Get a task's type from its name.

    Args:
        name (str): e.g. "mproject-31".

    Returns:
        str: e.g. "mproject".
    """
    return name.rsplit("-", 1)[0]


def lanes(tasks: dict[str, Any], by_core: bool) -> dict[Row, list[Bar]]:
    """Group tasks into Gantt rows, sorted by machine, then row number.

    SAGA's tasks go on their core. Wayline's go on numbered slots of their machine: a task takes the first free slot, so overlapping tasks get their own rows. A slot is not the real core (Linux picks that).

    Args:
        tasks (dict[str, Any]): The "tasks" of prediction.json or actual.json.
        by_core (bool): Rows by core (SAGA), or by slot (Wayline).

    Returns:
        dict[Row, list[Bar]]: Each row's tasks, in start order.
    """
    rows: dict[Row, list[Bar]] = {}
    for name, t in sorted(tasks.items(), key=lambda kv: (kv[1]["start"], kv[0])):
        if by_core:
            machine, core = t["node"].rsplit("-c", 1)
            row = (machine, int(core))
        else:
            i = 0
            while (
                rows.get((t["machine"], i))
                and rows[(t["machine"], i)][-1][2] > t["start"]
            ):
                i += 1
            row = (t["machine"], i)
        rows.setdefault(row, []).append((name, t["start"], t["end"]))
    return dict(sorted(rows.items()))


def type_colors(tasks: dict[str, Any]) -> dict[str, str]:
    """Give each task type a color, in order of first start.

    Args:
        tasks (dict[str, Any]): The "tasks" of prediction.json.

    Returns:
        dict[str, str]: Type -> color. The first eight types get TYPE_COLORS, the rest OTHER_COLOR.
    """
    order: list[str] = []
    for name, _ in sorted(tasks.items(), key=lambda kv: (kv[1]["start"], kv[0])):
        if task_type(name) not in order:
            order.append(task_type(name))
    return {
        kind: TYPE_COLORS[i] if i < len(TYPE_COLORS) else OTHER_COLOR
        for i, kind in enumerate(order)
    }


def text_color(fill: str) -> str:
    """Pick dark or white text, whichever reads better on a fill.

    Args:
        fill (str): The fill color, "#rrggbb".

    Returns:
        str: INK or SURFACE.
    """
    channels = [int(fill[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    luminance = 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
    return INK if luminance > 0.2 else SURFACE


def draw_panel(
    axis: Axes,
    rows: dict[Row, list[Bar]],
    colors: dict[str, str],
    row_prefix: str,
    title: str,
    makespan: float,
    xmax: float,
) -> None:
    """Draw one Gantt chart: a row per core or slot, bars colored by task type.

    A task is labeled only when its name fits inside its bar; the legend carries the types.

    Args:
        axis (Axes): Where to draw.
        rows (dict[Row, list[Bar]]): From lanes.
        colors (dict[str, str]): From type_colors.
        row_prefix (str): Before each row's number in its label: "c" (core) or "slot ".
        title (str): The panel's title.
        makespan (float): Where to draw the makespan line.
        xmax (float): The time axis's end.
    """
    fig = axis.get_figure(root=True)
    assert isinstance(fig, Figure)
    axis_px = axis.get_position().width * fig.get_figwidth() * fig.dpi
    char_px = LABEL_SIZE * 0.6 * fig.dpi / 72

    labels = []
    for y, ((machine, number), bars) in enumerate(rows.items()):
        labels.append(f"{machine.removeprefix('cse-')} {row_prefix}{number}")
        for name, start, end in bars:
            fill = colors.get(task_type(name), OTHER_COLOR)
            axis.barh(
                y,
                end - start,
                left=start,
                height=0.78,
                color=fill,
                edgecolor=SURFACE,
                linewidth=0.8,
            )
            if (end - start) / xmax * axis_px > (len(name) + 1) * char_px:
                axis.text(
                    (start + end) / 2,
                    y,
                    name,
                    ha="center",
                    va="center",
                    fontsize=LABEL_SIZE,
                    color=text_color(fill),
                )

    machines = [machine for machine, _ in rows]
    for y in range(1, len(machines)):
        if machines[y] != machines[y - 1]:
            axis.axhline(y - 0.5, color=INK_SECONDARY, linewidth=0.6)

    axis.axvline(makespan, color=INK_SECONDARY, linestyle="--", linewidth=1)
    axis.text(
        makespan,
        -0.6,
        f" makespan {makespan:.1f} s",
        ha="left",
        va="bottom",
        fontsize=LABEL_SIZE,
        color=INK_SECONDARY,
    )
    axis.set_yticks(
        range(len(labels)), labels, fontsize=LABEL_SIZE + 1, color=INK_SECONDARY
    )
    axis.set_ylim(len(labels) - 0.5, -0.9)
    axis.set_xlim(0, xmax)
    axis.set_title(title, fontsize=11, loc="left", color=INK)
    axis.grid(axis="x", color=GRID, linewidth=0.6)
    axis.set_axisbelow(True)
    axis.tick_params(axis="both", length=0, colors=INK_SECONDARY)
    for side in ("top", "right", "left"):
        axis.spines[side].set_visible(False)
    axis.spines["bottom"].set_color(GRID)


def draw(
    prediction: dict[str, Any],
    actual: dict[str, Any],
    graph: str,
    scheduler: str,
    path: pathlib.Path,
) -> None:
    """Draw SAGA's Gantt chart above Wayline's, on one time axis.

    Args:
        prediction (dict[str, Any]): prediction.json.
        actual (dict[str, Any]): actual.json.
        graph (str): The graph's name, for the title.
        scheduler (str): The scheduler, for the title.
        path (pathlib.Path): Where to save the image.
    """
    predicted_rows = lanes(prediction["tasks"], by_core=True)
    actual_rows = lanes(actual["tasks"], by_core=False)
    colors = type_colors(prediction["tasks"])
    xmax = (
        max(prediction["makespan"], actual["makespan"]) * 1.1
    )  # room for the makespan label

    # Each panel is its rows plus room for its title; the figure adds the title and legend.
    heights = [len(predicted_rows) + 1.5, len(actual_rows) + 1.5]
    fig, (top, bottom) = plt.subplots(
        2,
        1,
        sharex=True,
        figsize=(11, 1.8 + 0.3 * sum(heights)),
        gridspec_kw={"height_ratios": heights},
        layout="constrained",
        facecolor=SURFACE,
    )
    error = actual["makespan"] / prediction["makespan"] - 1
    fig.suptitle(
        f"{graph}: predicted {prediction['makespan']:.1f} s, measured {actual['makespan']:.1f} s ({error:+.1%})",
        x=0.01,
        ha="left",
        fontsize=13,
        color=INK,
    )
    run_id = actual["run"].rsplit("-", 1)[-1]
    draw_panel(
        top,
        predicted_rows,
        colors,
        "c",
        f"SAGA prediction ({scheduler.upper()}), by core",
        prediction["makespan"],
        xmax,
    )
    draw_panel(
        bottom,
        actual_rows,
        colors,
        "slot ",
        f"Wayline run {run_id}, by slot",
        actual["makespan"],
        xmax,
    )
    bottom.set_xlabel(
        "Seconds from the first task's start", fontsize=10, color=INK_SECONDARY
    )

    handles = [
        Patch(color=color, label=kind)
        for kind, color in colors.items()
        if color != OTHER_COLOR
    ]
    if OTHER_COLOR in colors.values():
        handles.append(Patch(color=OTHER_COLOR, label="other"))
    fig.legend(
        handles=handles,
        loc="outside lower center",
        ncol=min(len(handles), 8),
        frameon=False,
        fontsize=LABEL_SIZE + 1,
    )
    fig.savefig(path, dpi=150, facecolor=SURFACE)
    plt.close(fig)


def analyze(status_path: pathlib.Path) -> None:
    """Write actual.json and gantt.png next to a run's status.json.

    Args:
        status_path (pathlib.Path): out/<graph>/<run name>/runs/<odag name>/status.json.
    """
    rundir = status_path.parent
    templatedir = rundir.parent.parent  # out/<graph>/<run name>/
    prediction = json.loads(templatedir.joinpath("prediction.json").read_text())
    scheduler = json.loads(templatedir.joinpath("config.json").read_text())["scheduler"]

    actual = actual_from_status(json.loads(status_path.read_text()))
    rundir.joinpath("actual.json").write_text(json.dumps(actual, indent=2) + "\n")
    draw(prediction, actual, templatedir.parent.name, scheduler, rundir / "gantt.png")
    logging.info(
        "wrote %s/actual.json and gantt.png (makespan %.3f s vs. predicted %.3f s)",
        rundir,
        actual["makespan"],
        prediction["makespan"],
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="Analyze saved Wayline runs.")
    parser.add_argument(
        "status", nargs="+", type=pathlib.Path, help="runs/<odag>/status.json files"
    )
    args = parser.parse_args()
    for path in args.status:
        analyze(path)


if __name__ == "__main__":
    main()
