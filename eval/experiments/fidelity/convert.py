"""SAGA instance -> SAGA schedule and prediction -> Wayline ODAGTemplate.

Pipeline, for one instance and one Config (convert() runs it; generate.py lists the conversions you want; nothing here touches the cluster):

- load_instance: graphs/*.json -> dict
- to_task_graph: dict -> TaskGraph (costs in seconds, sizes in bytes)
- build_network: machines x C cores -> Network
- run_scheduler: SAGA scheduler -> Schedule
- node_order: Schedule -> {machine: [task, ...]} by predicted start
- to_template: everything -> ODAGTemplate YAML
- write_outputs: template.yml, instance.json, config.json, prediction.json

Execution model (see README): each machine is C cores, and each task uses one core.
"""

from dataclasses import asdict, dataclass, field
import hashlib
import itertools
import json
import logging
import math
import pathlib
import re
from typing import Any

import yaml

from saga import Network, Schedule, ScheduledTask, Scheduler, TaskGraph
from saga.schedulers import CpopScheduler, HeftScheduler

MACHINES = ["cse-lambda1", "cse-isha"]
IMAGE = "cse-lambda1:5000/wl-fidelity-task:latest"
NAMESPACE = "wl-runs"

# Measured 2026-10-27 (iperf3), bytes/s. Keep in sync with the ConfigMap.
BANDWIDTH = {
    ("cse-lambda1", "cse-isha"): 117_000_000,
    ("cse-isha", "cse-lambda1"): 117_625_000,
}
# Between cores of one machine: effectively free. Finite on purpose, since SAGA divides by it (see bridge.py).
LOCAL_BW = 1e12

SCHEDULERS: dict[str, type[Scheduler]] = {
    "heft": HeftScheduler,
    "cpop": CpopScheduler,
}


@dataclass(frozen=True)
class Config:
    """Settings for one conversion, saved as config.json with each output.

    Attributes:
        scheduler (str): SAGA scheduler, a key of SCHEDULERS.
        C (int): Cores per machine.
        mode (str): "sleep" or "cpu".
        speed (dict[str, float]): Speed per machine. Sleep mode: chosen (emulated). Cpu mode: measured, the machine's hash rate / hash_rate.
        sec_per_cost (float): Seconds per unit of task cost.
        bytes_per_size (float): Bytes per unit of edge size.
        hash_rate (float): Cpu mode: hashes/s of the reference machine (speed 1.0).
        memory (str | None): Memory for every task, e.g. "2Gi". None calculates it per task.
    """

    scheduler: str = "heft"
    C: int = 8
    mode: str = "sleep"
    speed: dict[str, float] = field(default_factory=lambda: {m: 1.0 for m in MACHINES})
    sec_per_cost: float = 1.0
    bytes_per_size: float = 1.0
    hash_rate: float = 0.0
    memory: str | None = None

    def __post_init__(self) -> None:
        if self.mode not in ("sleep", "cpu"):
            raise ValueError(f"Unknown mode {self.mode!r}: use sleep or cpu")
        if self.mode == "cpu" and self.hash_rate <= 0:
            raise ValueError("cpu mode needs hash_rate > 0, or tasks do no work")
        if set(self.speed) != set(MACHINES):
            raise ValueError(
                f"speed must cover exactly {MACHINES}, got {sorted(self.speed)}"
            )
        if min(self.speed.values()) <= 0:
            raise ValueError(f"speeds must be > 0, got {self.speed}")

    def run_name(self) -> str:
        """Name the run after its settings.

        Readable settings plus a hash of all of them, so that two Configs differing only in speed, scaling or memory never share a template name.

        Returns:
            str: e.g. "heft-c8-sleep-a5faff".
        """
        digest = hashlib.sha256(
            json.dumps(asdict(self), sort_keys=True).encode()
        ).hexdigest()
        return f"{self.scheduler}-c{self.C}-{self.mode}-{digest[:6]}"


def load_instance(path: pathlib.Path) -> dict[str, Any]:
    """Read an instance from graphs/.

    Args:
        path (pathlib.Path): The instance file.

    Returns:
        dict[str, Any]: The instance.

    Raises:
        ValueError: If an edge endpoint is not a task.
    """
    instance = json.loads(path.read_text())
    tasks = set(instance["tasks"])
    for src, dst, _ in instance["edges"]:
        if src not in tasks:
            raise ValueError(f"Edge source {src} is not a task")
        if dst not in tasks:
            raise ValueError(f"Edge destination {dst} is not a task")
    return instance


def to_task_graph(
    instance: dict[str, Any], sec_per_cost: float, bytes_per_size: float
) -> TaskGraph:
    """Build the SAGA task graph, with costs in seconds and sizes in bytes.

    Args:
        instance (dict[str, Any]): The instance.
        sec_per_cost (float): Seconds per unit of task cost.
        bytes_per_size (float): Bytes per unit of edge size.

    Returns:
        TaskGraph: The task graph.
    """
    return TaskGraph.create(
        tasks=[(name, cost * sec_per_cost) for name, cost in instance["tasks"].items()],
        dependencies=[
            (src, dst, size * bytes_per_size) for src, dst, size in instance["edges"]
        ],
    )


def machine_of(core_node: str) -> str:
    """Get the machine of a core node.

    Args:
        core_node (str): A core node, e.g. "cse-lambda1-c3".

    Returns:
        str: Its machine, e.g. "cse-lambda1".
    """
    return core_node.rsplit("-c", 1)[0]


def build_network(C: int, speed: dict[str, float]) -> Network:
    """Build the SAGA network: C core nodes per machine, "<machine>-c<i>".

    Cores of one machine share LOCAL_BW. Cores of different machines get the measured bandwidth, the minimum of both directions, since SAGA links are undirected (as saga-sidecar/bridge.py does). Every pair has an edge, self-loops included.

    Args:
        C (int): Cores per machine.
        speed (dict[str, float]): Speed per machine.

    Returns:
        Network: The network.
    """
    nodes = [(f"{machine}-c{i}", speed[machine]) for machine in speed for i in range(C)]
    edges = [
        (u, v, LOCAL_BW if machine_of(u) == machine_of(v) else min(BANDWIDTH.values()))
        for (u, _), (v, _) in itertools.combinations_with_replacement(nodes, 2)
    ]
    return Network.create(nodes=nodes, edges=edges)


def run_scheduler(name: str, network: Network, task_graph: TaskGraph) -> Schedule:
    """Schedule the task graph with a SAGA scheduler.

    The schedule holds each task's node, start and end: SAGA's prediction. Keep it, and do not use Wayline's status.predictedTasks.

    Args:
        name (str): The scheduler, a key of SCHEDULERS.
        network (Network): The network.
        task_graph (TaskGraph): The task graph.

    Returns:
        Schedule: The schedule.

    Raises:
        ValueError: If the scheduler is unknown.
    """
    if name not in SCHEDULERS:
        raise ValueError(f"Unknown scheduler {name}")
    return SCHEDULERS[name]().schedule(network, task_graph)


def real_tasks(schedule: Schedule) -> list[ScheduledTask]:
    """Get the scheduled tasks, without SAGA's fake source and sink.

    Args:
        schedule (Schedule): The schedule.

    Returns:
        list[ScheduledTask]: Every task except __super_source__ and __super_sink__, which Wayline has no pods for.
    """
    return [
        task
        for tasks in schedule.mapping.values()
        for task in tasks
        if not task.name.startswith("__super_")
    ]


def node_order(schedule: Schedule) -> dict[str, list[str]]:
    """Merge each machine's cores into one start order.

    The result feeds schedulerConfig.nodeOrder. Wayline enforces start order per machine (enactOrder: order), and tasks take any free core.

    Args:
        schedule (Schedule): The schedule.

    Returns:
        dict[str, list[str]]: Each machine's tasks, sorted by predicted start, then name.
    """
    by_machine: dict[str, list[tuple[float, str]]] = {}
    for task in real_tasks(schedule):
        by_machine.setdefault(machine_of(task.node), []).append((task.start, task.name))
    return {
        machine: [name for _, name in sorted(entries)]
        for machine, entries in by_machine.items()
    }


def check_k8s_name(name: str, max_len: int = 63) -> None:
    """Check that a name is a valid Kubernetes name (a DNS label).

    Pods and containers are named after tasks, and runs after templates.

    Args:
        name (str): The name.
        max_len (int, optional): Maximum length. Defaults to 63.

    Raises:
        ValueError: If the name is not valid.
    """
    if len(name) > max_len or not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", name):
        raise ValueError(
            f"{name!r} is not a valid Kubernetes name (max {max_len} chars)"
        )


def to_template(
    instance: dict[str, Any], cfg: Config, order: dict[str, list[str]]
) -> str:
    """Build the ODAGTemplate.

    Per task: image, command, dependencies, resources (cpu "1", memory), constraints (the machine SAGA chose; nodeOrder is only the order), one output "to-<consumer>" per out-edge, one input per in-edge, runtime and runtimeProfile (seconds / speed, per machine), and the FID_* env vars of task.py.

    Spec: scheduler random (the constraints decide the machine; "heft" here would mean Wayline's own HEFT), nodeOrder with enactOrder order, profiling disabled (we profile ourselves), and labels recording the settings, so every run is traceable.

    Built from the instance, not the TaskGraph, which may hold SAGA's __super_* tasks.

    Args:
        instance (dict[str, Any]): The instance.
        cfg (Config): The settings.
        order (dict[str, list[str]]): Each machine's start order, from node_order.

    Returns:
        str: The template as YAML.

    Raises:
        ValueError: If a task or the template name is not a valid Kubernetes name.
    """
    fid_speed = ",".join(f"{m}={s}" for m, s in cfg.speed.items())
    machine_for = {task: machine for machine, tasks in order.items() for task in tasks}

    outputs: dict[str, list[tuple[str, int]]] = {}
    inputs: dict[str, list[tuple[str, str, int]]] = {}
    for src, dst, size in instance["edges"]:
        nbytes = int(size * cfg.bytes_per_size)
        outputs.setdefault(src, []).append((f"to-{dst}", nbytes))
        inputs.setdefault(dst, []).append((src, f"to-{dst}", nbytes))

    tasks = []
    for name, cost in instance["tasks"].items():
        check_k8s_name(name)
        seconds = cost * cfg.sec_per_cost
        task_inputs = inputs.get(name, [])
        task_outputs = outputs.get(name, [])

        memory = cfg.memory
        if memory is None:
            # task.py holds payloads in memory, and the limit is hard (OOM kill).
            # 512 MiB + 2x is a safety margin, not a measurement.
            held = sum(n for *_, n in task_inputs) + sum(n for _, n in task_outputs)
            memory = f"{512 + math.ceil(2 * held / 2**20)}Mi"

        task: dict[str, Any] = {
            "name": name,
            "image": IMAGE,
            "command": ["python", "task.py"],
            "dependencies": [p for p, _, _ in task_inputs],
            "resources": {"cpu": "1", "memory": memory},
            "constraints": {"nodeNames": [machine_for[name]]},
            # The ODAG CRD types runtime as an integer (the template CRD allows a number, so
            # templates apply but their runs are rejected); runtimeProfile keeps the exact values.
            "runtime": max(1, round(seconds)),
            "runtimeProfile": {m: seconds / s for m, s in cfg.speed.items()},
            "env": [
                {"name": "FID_MODE", "value": cfg.mode},
                {"name": "FID_SECONDS", "value": str(seconds)},
                {"name": "FID_SPEED", "value": fid_speed},
                {"name": "FID_HASH_RATE", "value": str(cfg.hash_rate)},
                {
                    "name": "FID_INPUTS",
                    "value": ",".join(f"{p}.{o}" for p, o, _ in task_inputs),
                },
                {
                    "name": "FID_OUTPUTS",
                    "value": ",".join(f"{o}:{n}" for o, n in task_outputs),
                },
            ],
        }
        if task_inputs:
            task["inputs"] = [{"producer": p, "object": o} for p, o, _ in task_inputs]
        if task_outputs:
            task["outputs"] = [{"name": o, "dataSize": str(n)} for o, n in task_outputs]
        tasks.append(task)

    # Runs are named <template>-run-xxxxx and that name becomes a label value
    # (max 63), so leave room for the 10-char suffix.
    template_name = f"{instance['name']}-{cfg.run_name()}"
    check_k8s_name(template_name, max_len=53)

    template = {
        "apiVersion": "wl.io/v1",
        "kind": "ODAGTemplate",
        "metadata": {
            "name": template_name,
            "namespace": NAMESPACE,
            "labels": {
                "fidelity/c": str(cfg.C),
                "fidelity/mode": cfg.mode,
                "fidelity/scheduler": cfg.scheduler,
                "fidelity/sec-per-cost": str(cfg.sec_per_cost),
                "fidelity/bytes-per-size": str(cfg.bytes_per_size),
                "fidelity/hash-rate": str(cfg.hash_rate),
            },
            # "=" and "," are not allowed in label values
            "annotations": {"fidelity/speed": fid_speed},
        },
        "spec": {
            "scheduler": "random",
            "schedulerConfig": {"nodeOrder": order, "enactOrder": "order"},
            "profiling": {
                "enabled": False,
                "runtimeSource": "manual",
                "bandwidthSource": "external",
            },
            "retention": {"data": {"policy": "keepLatest", "keepRuns": 1}},
            "tasks": tasks,
        },
    }
    return yaml.safe_dump(template, sort_keys=False)


def write_outputs(
    outdir: pathlib.Path,
    template_yaml: str,
    instance: dict[str, Any],
    cfg: Config,
    schedule: Schedule,
) -> None:
    """Write one conversion's files, and create runs/ for run.py.

    Writes template.yml, instance.json (the exact input), config.json, and prediction.json (SAGA's makespan and each task's node, machine, start and end).

    Args:
        outdir (pathlib.Path): The output folder.
        template_yaml (str): The template, from to_template.
        instance (dict[str, Any]): The instance.
        cfg (Config): The settings.
        schedule (Schedule): The schedule.
    """
    outdir.joinpath("runs").mkdir(parents=True, exist_ok=True)

    prediction = {
        "makespan": schedule.makespan,
        "tasks": {
            task.name: {
                "node": task.node,
                "machine": machine_of(task.node),
                "start": task.start,
                "end": task.end,
            }
            for task in sorted(real_tasks(schedule), key=lambda t: (t.start, t.name))
        },
    }

    outdir.joinpath("template.yml").write_text(template_yaml)
    outdir.joinpath("instance.json").write_text(json.dumps(instance, indent=2) + "\n")
    outdir.joinpath("config.json").write_text(json.dumps(asdict(cfg), indent=2) + "\n")
    outdir.joinpath("prediction.json").write_text(
        json.dumps(prediction, indent=2) + "\n"
    )


def convert(path: pathlib.Path, cfg: Config, outroot: pathlib.Path) -> pathlib.Path:
    """Convert one instance with one Config.

    The template and prediction come from one schedule, so keep them together.

    Args:
        path (pathlib.Path): The instance file.
        cfg (Config): The settings.
        outroot (pathlib.Path): Where to write; the output goes to <outroot>/<graph name>/<run name>/.

    Returns:
        pathlib.Path: The output folder.
    """
    instance = load_instance(path)
    network = build_network(cfg.C, cfg.speed)
    task_graph = to_task_graph(instance, cfg.sec_per_cost, cfg.bytes_per_size)
    schedule = run_scheduler(cfg.scheduler, network, task_graph)
    template_yaml = to_template(instance, cfg, node_order(schedule))

    outdir = outroot / instance["name"] / cfg.run_name()
    write_outputs(outdir, template_yaml, instance, cfg, schedule)
    logging.info("wrote %s", outdir)
    return outdir
