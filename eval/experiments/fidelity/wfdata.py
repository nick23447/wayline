"""WfCommons workflows, read with SAGA's own loaders -> graphs/wfcommons/<name>.json.

Two sources, both through saga.schedulers.data.wfcommons:

- REAL: recorded runs from the WfCommons repos SAGA uses (pegasus-instances, makeflow-instances; archived, so they never change). SAGA's download_repo clones them once into ~/.saga/data, and its trace_to_digraph reads each file.
- SYNTHETIC: workflows WfGen generates from a recipe, via SAGA's get_workflows. Seeded, so a seed always gives the same graph. Its size is the recipe's smallest.

Local patch: SAGA 2.1.0 sends schema 1.6 (what the installed wfcommons writes) to its 1.4 parser, which crashes, and its 1.5 parser sets every edge to 1.0. trace_to_digraph below takes over for 1.5 and 1.6 (real runtimes and file sizes); 1.4 still goes to SAGA's parser. Remove it once SAGA is fixed. SAGA's own environment pins a wfcommons fork that writes 1.5, so there synthetic edges are all 1.0.

Never name a file here wfcommons.py: it would hide the wfcommons package that SAGA imports.

Edit REAL and SYNTHETIC, then run: python wfdata.py
"""

import json
import logging
import pathlib
import random
import re
from typing import Any

import networkx as nx
import numpy as np

from saga import EPS, TaskGraph
from saga.schedulers.data import wfcommons as saga_wfcommons

thisdir = pathlib.Path(__file__).resolve().parent
outdir = thisdir / "graphs" / "wfcommons"

# Graph name -> (SAGA workflow name, file in that workflow's repo folder). Keep names to 24 characters: the template name adds "-<scheduler>-c<C>-<mode>-<hash>" and must fit 53.
REAL: dict[str, tuple[str, str]] = {
    "1000genome-2ch-100k": ("1000genome", "1000genome-chameleon-2ch-100k-001.json"),
    "cycles-1l-1c-9p": ("cycles", "cycles-chameleon-1l-1c-9p-001.json"),
    "epigenomics-hep-1seq-50k": (
        "epigenomics",
        "epigenomics-chameleon-hep-1seq-50k-001.json",
    ),
    "montage-2mass-005d": ("montage", "montage-chameleon-2mass-005d-001.json"),
    "bwa-small": ("bwa", "bwa-chameleon-small-001.json"),
    "srasearch-10a": ("srasearch", "srasearch-chameleon-10a-001.json"),
}

# Graph name -> (recipe, seed). Recipes: blast, bwa, cycles, epigenomics, genome, montage, seismology, soykb, srasearch.
SYNTHETIC: dict[str, tuple[str, int]] = {}

HELPERS = {
    "SRC",
    "DST",
}  # get_workflows adds these around graphs with several sources or sinks
MAX_PREFIX = 30  # characters of the task type kept in a task's name

_saga_trace_to_digraph = saga_wfcommons.trace_to_digraph


def trace_to_digraph(path: str | pathlib.Path, recipe_name: str) -> nx.DiGraph:
    """Convert a WfCommons trace to a NetworkX DiGraph: SAGA's version, fixed for schema 1.5 and 1.6.

    Args:
        path (str | pathlib.Path): Path to the JSON trace file.
        recipe_name (str): Name of the recipe (passed on to SAGA's parser for 1.4).

    Returns:
        nx.DiGraph: The task graph, with runtimes (seconds) as node weights and file sizes (bytes) as edge weights.
    """
    trace = json.loads(pathlib.Path(path).read_text())
    if not trace.get("schemaVersion", "1.4").startswith(("1.5", "1.6")):
        return _saga_trace_to_digraph(path, recipe_name)

    spec = trace["workflow"]["specification"]
    runtimes = {
        t["id"]: t.get("runtimeInSeconds", EPS)
        for t in trace["workflow"].get("execution", {}).get("tasks", [])
    }
    sizes = {f["id"]: f.get("sizeInBytes", 0) for f in spec.get("files", [])}
    tasks = {t["id"]: t for t in spec["tasks"]}
    by_name = {t["name"]: i for i, t in tasks.items()}  # parents may be names

    graph = nx.DiGraph()
    for i in tasks:
        graph.add_node(i, weight=max(EPS, float(runtimes.get(i, EPS))))
    for i, t in tasks.items():
        for ref in t.get("parents", []):
            parent = ref if ref in tasks else by_name[ref]
            shared = set(tasks[parent].get("outputFiles", [])) & set(
                t.get("inputFiles", [])
            )
            size = float(sum(sizes.get(f, 0) for f in shared))
            graph.add_edge(parent, i, weight=max(EPS, size))
    return graph


saga_wfcommons.trace_to_digraph = (
    trace_to_digraph  # get_workflows looks it up when called
)


def task_name(label: str, index: int) -> str:
    """Turn a WfCommons task into a Kubernetes name, "<type>-<index>".

    The type drops the trailing id, lowercases, drops repeated words, and is cut at a word boundary, e.g. "individuals_ID0000001" -> "individuals-1".

    Args:
        label (str): The task's WfCommons name.
        index (int): The task's position in the graph, which makes the name unique.

    Returns:
        str: The name.
    """
    base = re.sub(r"_?(ID)?\d+$", "", label)
    words = [w for w in re.sub(r"[^a-z0-9]+", "-", base.lower()).split("-") if w]
    words = [w for i, w in enumerate(words) if i == 0 or w != words[i - 1]]
    while words and len("-".join(words)) > MAX_PREFIX:
        words.pop()
    return f"{'-'.join(words) or 'task'}-{index}"


def to_instance(
    task_graph: TaskGraph, name: str, source: str, labels: dict[str, str]
) -> dict[str, Any]:
    """Convert a SAGA task graph to our instance format (costs in seconds, sizes in bytes).

    Drops get_workflows' helper tasks and SAGA's fake source and sink. The original ids are kept in "original_ids".

    Args:
        task_graph (TaskGraph): The task graph.
        name (str): The graph's name.
        source (str): Where it came from.
        labels (dict[str, str]): Readable names for nodes, since SAGA names 1.4 nodes by bare id ("ID0000001").

    Returns:
        dict[str, Any]: The instance.
    """
    kept = [
        t.name
        for t in task_graph.tasks
        if t.name not in HELPERS and not t.name.startswith("__super_")
    ]
    names = {n: task_name(labels.get(n, n), i) for i, n in enumerate(kept, 1)}
    cost = {t.name: t.cost for t in task_graph.tasks}
    edges = [
        # SAGA stores "no data" as EPS
        [names[d.source], names[d.target], d.size if d.size > EPS else 0]
        for d in task_graph.dependencies
        if d.source in names and d.target in names
    ]
    return {
        "name": name,
        "source": source,
        "units": {"cost": "seconds", "size": "bytes"},
        "tasks": {names[n]: cost[n] for n in kept},
        "edges": edges,
        "original_ids": {names[n]: n for n in kept},
    }


def real(workflow: str, file: str, name: str) -> dict[str, Any]:
    """Load a recorded run from SAGA's instance repos.

    Args:
        workflow (str): SAGA's workflow name, a key of workflow_instances.
        file (str): The file in that workflow's repo folder.
        name (str): The graph's name.

    Returns:
        dict[str, Any]: The instance.
    """
    info = saga_wfcommons.workflow_instances[workflow]
    folder = pathlib.Path(info["glob"]).parent
    path = saga_wfcommons.download_repo(info["repo"]) / folder / file
    trace = json.loads(path.read_text())
    if "specification" in trace["workflow"]:
        labels = {
            t["id"]: t["name"] for t in trace["workflow"]["specification"]["tasks"]
        }
    else:
        labels = {t.get("id", t["name"]): t["name"] for t in trace["workflow"]["tasks"]}
    task_graph = TaskGraph.from_nx(saga_wfcommons.trace_to_digraph(path, workflow))
    return to_instance(task_graph, name, f"{info['repo']} {folder / file}", labels)


def synthetic(recipe: str, seed: int, name: str) -> dict[str, Any]:
    """Generate a workflow from a WfCommons recipe with SAGA's get_workflows.

    Args:
        recipe (str): The recipe.
        seed (int): The random seed.
        name (str): The graph's name.

    Returns:
        dict[str, Any]: The instance.
    """
    random.seed(seed)
    np.random.seed(seed)
    task_graph = saga_wfcommons.get_workflows(
        num=1, recipe_name=recipe, max_size_multiplier=1
    )[0]
    source = f"WfGen recipe {recipe}, seed {seed} (SAGA get_workflows)"
    return to_instance(task_graph, name, source, {})


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    outdir.mkdir(parents=True, exist_ok=True)
    instances = [real(wf, file, name) for name, (wf, file) in REAL.items()]
    instances += [synthetic(r, seed, name) for name, (r, seed) in SYNTHETIC.items()]
    for instance in instances:
        outdir.joinpath(f"{instance['name']}.json").write_text(
            json.dumps(instance, indent=2) + "\n"
        )
        n_bytes = sum(size for *_, size in instance["edges"])
        logging.info(
            "%s: %d tasks, %d edges, %.1f MB on edges",
            instance["name"],
            len(instance["tasks"]),
            len(instance["edges"]),
            n_bytes / 1e6,
        )


if __name__ == "__main__":
    main()
