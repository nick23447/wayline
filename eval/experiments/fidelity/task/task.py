"""Fidelity dummy task: read inputs, do work, send named outputs.

One image serves every task; everything task-specific comes from env vars (see ../README.md). Modes:

- sleep: sleep FID_SECONDS / speed[node]. Compute is exact.
- cpu: FID_SECONDS * FID_HASH_RATE hashes. Real compute and contention; the work is fixed, so the machine's real speed sets how long it takes.

Modeled on eval/experiments/E11/tasks/task.py, except payloads must be random bytes: the data agent gzips transfers, so zeros are nearly free.
"""

import hashlib
import os
import random
import time

from wl import WlTask


def parse_map(text: str, sep: str) -> dict[str, str]:
    """Parse a "key<sep>value,..." list.

    Args:
        text (str): e.g. "a=1,b=2". Empty gives {}.
        sep (str): The key-value separator, "=" or ":".

    Returns:
        dict[str, str]: e.g. {"a": "1", "b": "2"}.
    """
    result: dict[str, str] = {}
    for item in text.split(","):
        if not item.strip():
            continue
        key, value = item.split(sep, 1)
        result[key] = value
    return result


def node_speed(node: str) -> float:
    """Get this node's speed from FID_SPEED.

    Args:
        node (str): The node.

    Returns:
        float: Its speed; 1.0 if FID_SPEED does not list it.

    Raises:
        ValueError: If the speed is not positive.
    """
    speed = float(parse_map(os.environ.get("FID_SPEED", ""), "=").get(node, 1.0))
    if speed <= 0:
        raise ValueError(f"FID_SPEED for {node} must be > 0, got {speed}")
    return speed


def read_inputs(task: WlTask) -> int:
    """Read every input in FID_INPUTS.

    Inputs are read even though they are not used: reading is part of the real cost being measured.

    Args:
        task (WlTask): The task.

    Returns:
        int: Total bytes read.
    """
    total = 0
    for peer in os.environ.get("FID_INPUTS", "").split(","):
        if not peer.strip():
            continue
        data = task.recv_raw(peer=peer)
        total += len(data)
        del data
    return total


def do_work(mode: str, seconds: float, speed: float) -> None:
    """Do `seconds` of work, as measured at speed 1.0.

    sleep: time.sleep(seconds / speed). Sleeping uses no CPU, so the speed is emulated.
    cpu: seconds * FID_HASH_RATE iterations of d = hashlib.sha256(d).digest() (see E11's spin()). Speed is not applied: the machine's real speed already sets the time.

    Args:
        mode (str): "sleep" or "cpu".
        seconds (float): Work, in seconds at speed 1.0.
        speed (float): This node's speed.

    Raises:
        ValueError: If the mode is unknown, or FID_HASH_RATE is not set in cpu mode.
    """
    if mode == "sleep":
        time.sleep(seconds / speed)
    elif mode == "cpu":
        hash_rate = os.environ.get("FID_HASH_RATE", "")
        if not hash_rate:
            raise ValueError("FID_HASH_RATE must be set in cpu mode")
        d = b"wl-fidelity"
        for _ in range(int(seconds * float(hash_rate))):
            d = hashlib.sha256(d).digest()
    else:
        raise ValueError(f"Unknown FID_MODE {mode!r}: use sleep or cpu")


PAYLOAD_BLOCK = 2**20  # 1 MiB


def payload(nbytes: int) -> bytes:
    """Make incompressible bytes, not zeros, since the agent gzips.

    Tiles one random 1 MiB block. random.randbytes alone fails above ~268 MB (it builds one integer of nbytes * 8 bits, which must fit a C int), and tiling is also much faster. gzip still cannot compress it: it only finds repeats within 32 KiB, and the block repeats every 1 MiB.

    Args:
        nbytes (int): Number of bytes.

    Returns:
        bytes: The payload.
    """
    block = random.randbytes(min(nbytes, PAYLOAD_BLOCK))
    count, remainder = divmod(nbytes, PAYLOAD_BLOCK)
    return block * count + block[:remainder]


def send_outputs(task: WlTask) -> None:
    """Send each output in FID_OUTPUTS ("object:bytes,...").

    A leaf task (no outputs) sends b"done", as E11 does.

    Args:
        task (WlTask): The task.
    """
    outputs = parse_map(os.environ.get("FID_OUTPUTS", ""), ":")
    if not outputs:
        task.send_raw(b"done")
        return
    for name, size in outputs.items():
        data = payload(int(size))
        task.send_raw(name, data)
        del data


def main() -> None:
    task = WlTask()
    node = task.node  # set from NODE_NAME (downward API)
    mode = os.environ.get("FID_MODE", "sleep")
    seconds = float(os.environ["FID_SECONDS"])

    in_bytes = read_inputs(task)
    speed = node_speed(node)

    start = time.perf_counter()
    do_work(mode, seconds, speed)
    elapsed = time.perf_counter() - start

    send_outputs(task)
    # The task's output line, read from the pod log (run.py saves it in logs.txt).
    print(
        f"[fidelity] task={task.name} node={node} mode={mode} "
        f"planned={seconds / speed:.3f} measured={elapsed:.3f} in_bytes={in_bytes}",
        flush=True,
    )
    task.close()


if __name__ == "__main__":
    main()
