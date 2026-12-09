from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


TRACE_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Shanghai")
SENSITIVE_KEY = re.compile(
    r"(authorization|proxy-authorization|cookie|set-cookie|api[-_]?key|"
    r"token|secret|password)",
    re.IGNORECASE,
)
SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def now() -> datetime:
    return datetime.now(TRACE_TIMEZONE)


def timestamp(value: datetime | None = None) -> str:
    return (value or now()).isoformat(timespec="milliseconds")


def epoch_ms(value: datetime | None = None) -> int:
    return int((value or now()).timestamp() * 1000)


def new_action_id() -> str:
    return uuid.uuid4().hex


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_name(value: str, limit: int = 120) -> str:
    cleaned = SAFE_NAME.sub("-", value).strip("-")
    return (cleaned or "artifact")[:limit]


def redact(value: Any, *, key: str = "") -> Any:
    if key and SENSITIVE_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(item_key): redact(item_value, key=str(item_key)) for item_key, item_value in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [redact(item) for item in value]
    return value


def describe_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {
            "type": "bytes",
            "size": len(value),
            "sha256": sha256_bytes(value),
            "preview_hex": value[:64].hex(),
        }
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): describe_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [describe_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return {
        "type": type(value).__name__,
        "repr": repr(value)[:1000],
    }


def describe_request(kwargs: dict[str, Any]) -> dict[str, Any]:
    described: dict[str, Any] = {}
    if "json" in kwargs:
        described["json"] = describe_value(redact(kwargs["json"]))
    if "data" in kwargs:
        described["data"] = describe_value(redact(kwargs["data"]))
    if "files" in kwargs:
        files = kwargs["files"]
        uploads: list[dict[str, Any]] = []
        items = files.items() if isinstance(files, dict) else []
        for field_name, value in items:
            values = value if isinstance(value, list) else [value]
            for item in values:
                if isinstance(item, tuple):
                    filename = str(item[0]) if len(item) > 0 else ""
                    content = item[1] if len(item) > 1 else b""
                    content_type = str(item[2]) if len(item) > 2 else ""
                else:
                    filename = str(item)
                    content = b""
                    content_type = ""
                payload = content.encode("utf-8") if isinstance(content, str) else content
                payload = payload if isinstance(payload, bytes) else b""
                uploads.append(
                    {
                        "field": field_name,
                        "filename": filename,
                        "content_type": content_type,
                        "size": len(payload),
                        "sha256": sha256_bytes(payload),
                    }
                )
        described["files"] = uploads
    return described


def response_body(
    *,
    body: Any,
    raw_content: bytes,
    content_type: str,
    artifact_dir: Path,
    sequence: int,
    max_inline_bytes: int,
) -> tuple[Any, Path | None]:
    if body is not None and not isinstance(body, (bytes, bytearray)):
        return describe_value(redact(body)), None
    if isinstance(body, (bytes, bytearray)):
        raw_content = bytes(body)
    is_text = (
        content_type.startswith("text/")
        or "json" in content_type
        or "xml" in content_type
        or "javascript" in content_type
    )
    if is_text and len(raw_content) <= max_inline_bytes:
        return raw_content.decode("utf-8", errors="replace"), None

    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifact_path = artifact_dir / f"http-{sequence:04d}-response.bin"
    artifact_path.write_bytes(raw_content)
    return (
        {
            "type": "artifact",
            "size": len(raw_content),
            "sha256": sha256_bytes(raw_content),
            "content_type": content_type,
            "artifact": str(artifact_path.relative_to(artifact_dir.parent)),
        },
        artifact_path,
    )


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(content, encoding="utf-8")
    os.replace(temporary, path)


def write_json(path: Path, value: Any) -> None:
    write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n",
    )


def _trace_date_dirs(root: Path, started_epoch: float) -> list[Path]:
    if not root.exists() or not root.is_dir():
        return []
    start_local = datetime.fromtimestamp(started_epoch, TRACE_TIMEZONE).date()
    end_local = datetime.now(TRACE_TIMEZONE).date()
    candidates: list[Path] = []
    day = start_local - timedelta(days=1)
    final_day = end_local + timedelta(days=1)
    while day <= final_day:
        path = root / day.isoformat()
        if path.is_dir():
            candidates.append(path)
        day += timedelta(days=1)
    return candidates


def _matching_line_ranges(lines: list[str], marker: str) -> list[tuple[int, int]]:
    matches = [index for index, line in enumerate(lines) if marker in line]
    if not matches:
        return []
    ranges: list[tuple[int, int]] = []
    for index in matches:
        start = max(0, index - 250)
        end = min(len(lines), index + 400)
        if ranges and start <= ranges[-1][1]:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end))
        else:
            ranges.append((start, end))
    return ranges


def collect_trace_evidence(
    *,
    run_dir: Path,
    trace_root: Path,
    run_id: str,
    case_markers: dict[str, str],
    started_epoch: float,
) -> dict[str, Any]:
    trace_dir = run_dir / "llm_decision_trace"
    matched_dir = trace_dir / "matched"
    source_dir = trace_dir / "source"
    index_path = trace_dir / "index.json"

    if not case_markers:
        result = {
            "status": "not_required",
            "trace_root": str(trace_root),
            "run_id": run_id,
            "cases": [],
            "scanned_files": 0,
            "matched_files": 0,
        }
        write_json(index_path, result)
        return result

    if not trace_root.exists():
        result = {
            "status": "unavailable",
            "trace_root": str(trace_root),
            "run_id": run_id,
            "cases": [
                {
                    "case": case_key,
                    "marker": marker,
                    "status": "unavailable",
                    "matches": [],
                }
                for case_key, marker in sorted(case_markers.items())
            ],
            "scanned_files": 0,
            "matched_files": 0,
        }
        write_json(index_path, result)
        return result

    trace_files: list[Path] = []
    for directory in _trace_date_dirs(trace_root, started_epoch):
        trace_files.extend(directory.rglob("*.log"))
    trace_files = sorted(set(trace_files))

    matched_files = 0
    case_matches: dict[str, list[dict[str, Any]]] = {
        case_key: [] for case_key in case_markers
    }
    copied_sources: list[Path] = []

    for trace_file in trace_files:
        try:
            content = trace_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if run_id not in content:
            continue
        matched_files += 1
        lines = content.splitlines()
        relative = trace_file.relative_to(trace_root)
        destination = source_dir / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(trace_file, destination)
        copied_sources.append(destination)

        for case_key, marker in case_markers.items():
            for line_start, line_end in _matching_line_ranges(lines, marker):
                case_matches[case_key].append(
                    {
                        "source": str(destination.relative_to(run_dir)),
                        "source_trace": str(trace_file),
                        "line_start": line_start + 1,
                        "line_end": line_end,
                    }
                )

    cases: list[dict[str, Any]] = []
    for case_key, marker in sorted(case_markers.items()):
        matches = case_matches[case_key]
        status = "captured" if matches else "missing"
        cases.append(
            {
                "case": case_key,
                "marker": marker,
                "status": status,
                "matches": matches,
            }
        )
        if not matches:
            continue
        excerpts: list[str] = []
        for match in matches:
            source = run_dir / match["source"]
            lines = source.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(0, int(match["line_start"]) - 1)
            end = min(len(lines), int(match["line_end"]))
            excerpts.append(
                f"===== {match['source_trace']} lines {start + 1}-{end} =====\n"
                + "\n".join(f"{line_no + 1}: {lines[line_no]}" for line_no in range(start, end))
            )
        destination = matched_dir / f"{safe_name(case_key)}.log"
        write_text(destination, "\n\n".join(excerpts) + "\n")

    captured = sum(case["status"] == "captured" for case in cases)
    if captured == len(cases):
        status = "captured"
    elif captured:
        status = "partial"
    else:
        status = "missing"

    result = {
        "status": status,
        "trace_root": str(trace_root),
        "run_id": run_id,
        "cases": cases,
        "scanned_files": len(trace_files),
        "matched_files": matched_files,
        "copied_source_files": [str(path.relative_to(run_dir)) for path in copied_sources],
    }
    write_json(index_path, result)
    return result


def build_artifact_manifest(run_dir: Path) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    excluded = {"artifact_manifest.json", "sha256sums.txt"}
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file() or path.name in excluded:
            continue
        stat = path.stat()
        files.append(
            {
                "path": str(path.relative_to(run_dir)),
                "size": stat.st_size,
                "sha256": sha256_file(path),
                "modified_at": timestamp(datetime.fromtimestamp(stat.st_mtime).astimezone()),
            }
        )
    return {
        "run_id": run_dir.name,
        "generated_at": timestamp(),
        "file_count": len(files),
        "total_size": sum(item["size"] for item in files),
        "files": files,
    }


def write_checksums(run_dir: Path) -> Path:
    lines: list[str] = []
    for path in sorted(run_dir.rglob("*")):
        if not path.is_file() or path.name == "sha256sums.txt":
            continue
        lines.append(f"{sha256_file(path)}  {path.relative_to(run_dir).as_posix()}")
    path = run_dir / "sha256sums.txt"
    write_text(path, "\n".join(lines) + "\n")
    return path


def write_results_readme(run_dir: Path, archive_name: str) -> Path:
    content = f"""# AgentB Blackbox Results

Run ID: `{run_dir.name}`

## Start here

1. `report.html`: human-readable run report.
2. `summary.json`: pass/fail result and gate status.
3. `actions.ndjson`: ordered action timeline.
4. `runner.log`: chronological runner log.
5. `cases/<case>/actions.ndjson`: case-scoped action timeline.
6. `cases/<case>/requests.ndjson`: exact HTTP request/response records.
7. `cases/<case>/stream.ndjson`: raw and parsed SSE events.
8. `llm_decision_trace/index.json`: trace correlation status.
9. `llm_decision_trace/matched/`: extracts containing the case marker.
10. `llm_decision_trace/source/`: matched AgentB trace source files.
11. `cases/<case>/artifacts/`: downloaded and generated files.
12. `artifact_manifest.json` and `sha256sums.txt`: integrity data.

Archive: `{archive_name}`

No test business data cleanup is performed by this runner.
"""
    path = run_dir / "results_readme.md"
    write_text(path, content)
    return path


def create_archive(run_dir: Path, archive_dir: Path) -> Path:
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_path = archive_dir / f"{run_dir.name}.tar.gz"
    temporary = archive_dir / f".{run_dir.name}.{uuid.uuid4().hex}.tar.gz.tmp"
    with tarfile.open(temporary, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        archive.add(run_dir, arcname=run_dir.name)
    os.replace(temporary, archive_path)
    checksum_path = archive_path.with_name(f"{archive_path.name}.sha256")
    write_text(checksum_path, f"{sha256_file(archive_path)}  {archive_path.name}\n")
    return archive_path
