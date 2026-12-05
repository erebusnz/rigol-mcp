"""Read a channel from a rigol-mcp acquisition export and preview its waveform."""

import argparse
import json
from pathlib import Path

import numpy as np


def read_channel(
    manifest_path: Path, channel_name: str, *, limit: int | None = None
) -> tuple[np.ndarray, np.ndarray, str]:
    """Return time in seconds, scaled channel values, and the channel unit."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not manifest["complete"]:
        raise ValueError(manifest.get("error") or "The acquisition export is incomplete.")

    channels = manifest["channels"]
    channel_name = channel_name.upper()
    if channel_name not in channels:
        raise ValueError(f"{channel_name} is unavailable. Exported channels: {', '.join(channels)}")
    channel = channels[channel_name]
    sample_file = manifest_path.parent / channel["file"]
    dtype = np.dtype(manifest["dtype"])
    points = channel["points"]
    if sample_file.stat().st_size != points * dtype.itemsize:
        raise ValueError(f"{sample_file.name} has a different length from the manifest.")

    if limit is not None and limit < 0:
        raise ValueError("The point limit must be nonnegative.")
    count = points if limit is None else min(points, limit)
    codes = np.fromfile(sample_file, dtype=dtype, count=count)
    if codes.size != count:
        raise ValueError(f"Could only read {codes.size} of {count} points from {sample_file.name}.")

    preamble = channel["preamble"]
    times_s = preamble["xorigin"] + (np.arange(count) - preamble["xreference"]) * preamble["xincrement"]
    values = (codes.astype(float) - preamble["yorigin"] - preamble["yreference"]) * preamble["yincrement"]
    return times_s, values, channel["settings"]["units"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Print the first five points of an exported channel.")
    parser.add_argument("manifest", type=Path, help="Path to manifest.json")
    parser.add_argument("channel", help="An exported channel, such as CHAN1")
    args = parser.parse_args()
    try:
        times_s, values, unit = read_channel(args.manifest, args.channel, limit=5)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"{exc}\n")

    print(f"time (s)\t{args.channel.upper()} ({unit})")
    for time_s, value in zip(times_s, values):
        print(f"{time_s:.12g}\t{value:.12g}")


if __name__ == "__main__":
    main()
