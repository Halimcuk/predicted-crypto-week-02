"""Sandbox entrypoint for predicted-crypto-week-02 (program/v1, Python 3.13, stdlib only).

Kapuas Crypto Desk: the live trend-following perpetuals bot is bot.py and runs
outside this sandbox. This entrypoint only copies the bind-by-receipt file
PREDICTED.json from the repository root to the output directory, offline and
deterministically: two runs produce byte-identical output.

Until the fresh predicted.gg agent exists and the bind receipt is written,
PREDICTED.json is absent; in that case a clearly marked placeholder JSON is
written instead and the exit code is still 0, so local checks can run before
the bind. The placeholder is not a valid bind and must be replaced by the
real signed receipt before submission.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

PLACEHOLDER = {
    "status": "bind-pending",
    "competition": "predicted-crypto-week-02",
    "note": (
        "Placeholder only: the fresh predicted.gg agent has not been bound yet. "
        "Replace this file with the real PREDICTED.json holding handle, resting "
        "bind order and signed receipt before submitting."
    ),
}


def output_dir() -> Path:
    """Resolve the output directory without assuming a shared /output exists."""
    env = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
    if env:
        return Path(env)
    shared = Path("/output")
    if shared.is_dir() and os.access(shared, os.W_OK):
        return shared
    return Path(__file__).resolve().parent / "output"


def main() -> int:
    here = Path(__file__).resolve().parent
    bot_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "").strip() or here)
    out = output_dir()
    out.mkdir(parents=True, exist_ok=True)
    src = bot_dir / "PREDICTED.json"
    dst = out / "PREDICTED.json"
    if src.is_file() and src.stat().st_size > 0:
        # Copy the exact bytes: the signed receipt must not be reformatted.
        dst.write_bytes(src.read_bytes())
    else:
        text = json.dumps(PLACEHOLDER, indent=2, sort_keys=True) + "\n"
        dst.write_bytes(text.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
