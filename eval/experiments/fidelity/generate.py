"""Convert datasets to Wayline templates: edit main(), then run this.

Each convert() call converts one graph with its own settings (see Config in convert.py). The last argument is where its output goes, so use subfolders to organize them. Run with PYTHONHASHSEED=0, so SAGA breaks ties the same way every time.
"""

import logging
import pathlib

from convert import Config, convert

thisdir = pathlib.Path(__file__).resolve().parent
graphsdir = thisdir / "graphs"
outdir = thisdir / "out"

# WfCommons graphs run in real seconds and bytes, except srasearch: its longest path is ~17 min and its edges ~1.8 GB, so both are scaled by the same factor (keeps the schedule's shape).
WFCOMMONS_SCALE = {"srasearch-10a": 0.25}


def main() -> None:
    logging.basicConfig(level=logging.INFO)

    convert(graphsdir / "smoke.json", Config(scheduler="heft", C=8), outdir)
    convert(graphsdir / "smoke.json", Config(scheduler="cpop", C=8), outdir)

    # WfCommons: run wfdata.py first.
    for path in sorted(graphsdir.joinpath("wfcommons").glob("*.json")):
        scale = WFCOMMONS_SCALE.get(path.stem, 1.0)
        for scheduler in ("heft", "cpop"):
            cfg = Config(
                scheduler=scheduler, C=8, sec_per_cost=scale, bytes_per_size=scale
            )
            convert(path, cfg, outdir / "wfcommons")


if __name__ == "__main__":
    main()
