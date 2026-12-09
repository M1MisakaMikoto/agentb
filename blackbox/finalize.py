from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from observability import (
    build_artifact_manifest,
    create_archive,
    sha256_file,
    timestamp,
    write_checksums,
    write_json,
    write_results_readme,
)


def finalize_run(
    *,
    run_dir: Path,
    archive_dir: Path,
    pytest_exit_code: int,
) -> Path:
    if not run_dir.is_dir():
        raise FileNotFoundError(f"Run directory does not exist: {run_dir}")

    summary_path = run_dir / "summary.json"
    if not summary_path.exists():
        raise FileNotFoundError(f"Summary does not exist: {summary_path}")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))

    archive_path = archive_dir / f"{run_dir.name}.tar.gz"
    archive_manifest = {
        "run_id": run_dir.name,
        "generated_at": timestamp(),
        "pytest_exit_code": pytest_exit_code,
        "archive": str(archive_path),
        "archive_checksum": str(archive_path.with_name(f"{archive_path.name}.sha256")),
        "gate": summary.get("gate", {}),
        "trace_capture": summary.get("trace_capture", {}),
    }
    write_json(run_dir / "archive_manifest.json", archive_manifest)
    write_results_readme(run_dir, archive_path.name)
    write_json(run_dir / "artifact_manifest.json", build_artifact_manifest(run_dir))
    write_checksums(run_dir)

    archive = create_archive(run_dir, archive_dir)
    post_archive = {
        **archive_manifest,
        "archive_size": archive.stat().st_size,
        "archive_sha256": sha256_file(archive),
        "archived_at": timestamp(),
    }
    write_json(archive_dir / f"{run_dir.name}.archive.json", post_archive)
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Finalize and package AgentB blackbox results.")
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--archive-dir", type=Path)
    parser.add_argument("--pytest-exit-code", type=int)
    args = parser.parse_args(argv)

    run_id = os.getenv("AGENTB_BLACKBOX_RUN_ID", "").strip()
    results_dir = Path(os.getenv("AGENTB_BLACKBOX_RESULTS_DIR", "/results"))
    run_dir = args.run_dir or results_dir / run_id
    archive_dir = args.archive_dir or results_dir
    pytest_exit_code = (
        args.pytest_exit_code
        if args.pytest_exit_code is not None
        else int(os.getenv("AGENTB_BLACKBOX_PYTEST_EXIT_CODE", "0"))
    )

    try:
        archive = finalize_run(
            run_dir=run_dir,
            archive_dir=archive_dir,
            pytest_exit_code=pytest_exit_code,
        )
    except Exception as exc:
        print(f"[finalize] failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 4

    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    gate_status = summary.get("gate", {}).get("status", "unknown")
    print(f"[finalize] archive={archive}")
    print(f"[finalize] archive_sha256={sha256_file(archive)}")
    print(f"[finalize] gate={gate_status}")
    return 0 if gate_status == "passed" and pytest_exit_code == 0 else 3


if __name__ == "__main__":
    raise SystemExit(main())
