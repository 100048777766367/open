"""Bodhi Open Engine v2.0 — Real 5-Level Repository Dissector (Tree -> Dir -> File SHA-256 -> AST Code).

Reads TARGET_REPO in an isolated read-only directory (/tmp/bodhi_dissector) without ever
mutating the donor repository, writes both /tmp/bodhi_dissector/*_out.json (for downstream `tag`)
and persistent synapses/dissection_dossier.json + synapse_forward.json + README.md.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

OWNER = os.environ.get("REPO_OWNER", "100048777766367")
TARGET_REPO = os.environ.get("TARGET_REPO", "retina").strip() or "retina"
LOCAL_TARGET_DIR = os.environ.get("LOCAL_TARGET_DIR", "").strip()
DISSECTOR_DIR = Path(os.environ.get("BODHI_DISSECTOR_DIR", "/tmp/bodhi_dissector"))
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", ".mypy_cache", ".pytest_cache"}


def acquire_target(target_repo: str) -> tuple[Path, str]:
    if LOCAL_TARGET_DIR and Path(LOCAL_TARGET_DIR).is_dir():
        return Path(LOCAL_TARGET_DIR), "local_dir"
    DISSECTOR_DIR.mkdir(parents=True, exist_ok=True)
    dest = DISSECTOR_DIR / target_repo
    if not dest.exists():
        url = f"https://github.com/{OWNER}/{target_repo}.git"
        res = subprocess.run(["git", "clone", "--depth", "1", url, str(dest)], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"Unable to clone {url}: {res.stderr.strip()}")
    commit_res = subprocess.run(["git", "-C", str(dest), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    commit_sha = commit_res.stdout.strip() if commit_res.returncode == 0 else "unknown"
    return dest, commit_sha


def dissect_repo(scan_root: Path, target_repo: str) -> dict[str, Any]:
    paths: list[str] = []
    directories: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    classes: list[dict[str, Any]] = []
    functions: list[dict[str, Any]] = []
    lang_counts: dict[str, int] = {}

    for root, dirnames, filenames in os.walk(scan_root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        rel_dir = os.path.relpath(root, scan_root).replace("\\", "/")
        depth = 0 if rel_dir == "." else rel_dir.count("/") + 1
        visible_files = [f for f in sorted(filenames) if not f.endswith((".pyc", ".pyo"))]
        if rel_dir != ".":
            paths.append(rel_dir)
        directories.append({"path": rel_dir, "depth": depth, "file_count": len(visible_files)})

        for fname in visible_files:
            full_path = Path(root) / fname
            rel_path = os.path.relpath(full_path, scan_root).replace("\\", "/")
            paths.append(rel_path)
            try:
                raw = full_path.read_bytes()
            except OSError:
                continue
            ext = full_path.suffix.lower() or ("dockerfile" if "dockerfile" in fname.lower() else "(none)")
            lang_counts[ext] = lang_counts.get(ext, 0) + 1
            is_binary = b"\x00" in raw[:1024]
            files.append({
                "path": rel_path,
                "size_bytes": len(raw),
                "size": len(raw),
                "is_binary": is_binary,
                "hash": hashlib.sha256(raw).hexdigest()[:16],
            })
            if fname.endswith(".py") and not is_binary:
                src = raw.decode("utf-8", errors="ignore")
                try:
                    tree = ast.parse(src)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.ClassDef):
                            classes.append({"file": rel_path, "name": node.name, "line": node.lineno})
                        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            snip = (ast.get_source_segment(src, node) or "")[:300]
                            functions.append({"file": rel_path, "name": node.name, "line": node.lineno, "snippet": snip})
                except SyntaxError:
                    pass
            elif fname.endswith((".js", ".ts", ".go", ".rs", ".java", ".c", ".cpp")) and not is_binary:
                src_lines = raw.decode("utf-8", errors="ignore").splitlines()
                for lno, line in enumerate(src_lines, 1):
                    cm = re.search(r"^\s*(?:export\s+)?class\s+([A-Za-z0-9_]+)", line)
                    if cm:
                        classes.append({"file": rel_path, "name": cm.group(1), "line": lno})
                    fm = re.search(r"^\s*(?:export\s+)?(?:async\s+)?(?:function|func|fn)\s+([A-Za-z0-9_]+)\s*\(", line)
                    if fm:
                        functions.append({"file": rel_path, "name": fm.group(1), "line": lno, "snippet": line.strip()[:200]})

    # Also write /tmp/bodhi_dissector/*_out.json for downstream open-* / tag pipeline compatibility
    try:
        DISSECTOR_DIR.mkdir(parents=True, exist_ok=True)
        (DISSECTOR_DIR / "tree_out.json").write_text(json.dumps({"repo": target_repo, "paths": paths}, indent=2), encoding="utf-8")
        (DISSECTOR_DIR / "dir_out.json").write_text(json.dumps({"directories": directories}, indent=2), encoding="utf-8")
        (DISSECTOR_DIR / "file_out.json").write_text(json.dumps({"files": files}, indent=2), encoding="utf-8")
        (DISSECTOR_DIR / "code_out.json").write_text(json.dumps({"classes": classes, "functions": functions}, indent=2), encoding="utf-8")
    except OSError:
        pass

    return {
        "repo": target_repo,
        "summary": {
            "total_paths": len(paths),
            "directory_count": len(directories),
            "file_count": len(files),
            "total_bytes": sum(f["size_bytes"] for f in files),
            "class_count": len(classes),
            "function_count": len(functions),
            "extensions": dict(sorted(lang_counts.items())),
        },
        "directories": directories,
        "files": files,
        "classes": classes,
        "functions": [{"file": fn["file"], "name": fn["name"], "line": fn["line"]} for fn in functions],
    }


def main() -> dict[str, Any]:
    scan_root, commit_sha = acquire_target(TARGET_REPO)
    dossier = dissect_repo(scan_root, TARGET_REPO)

    Path("synapses").mkdir(parents=True, exist_ok=True)
    state_file = Path("synapses/state.json")
    prev_epoch = 0
    if state_file.is_file():
        try:
            prev_epoch = int(json.loads(state_file.read_text(encoding="utf-8")).get("generation_epoch", 0))
        except Exception:
            pass
    epoch = prev_epoch + 1
    ts = int(time.time())
    utc_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    cid = hashlib.shake_256(
        f"open_v2_{epoch}_{TARGET_REPO}_{commit_sha}_{dossier['summary']['file_count']}".encode("utf-8")
    ).hexdigest(64)

    dossier["epoch"] = epoch
    dossier["commit_sha"] = commit_sha
    dossier["updated_utc"] = utc_str
    dossier["quantum_cid"] = cid

    Path("synapses/dissection_dossier.json").write_text(json.dumps(dossier, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    state_file.write_text(
        json.dumps(
            {
                "generation_epoch": epoch,
                "last_timestamp": ts,
                "updated_utc": utc_str,
                "target_repo": TARGET_REPO,
                "commit_sha": commit_sha,
                "summary": dossier["summary"],
                "quantum_cid": cid,
                "status": "open_v2_dissected",
            },
            indent=4,
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    Path("synapse_forward.json").write_text(
        json.dumps(
            {
                "contract": "bodhi.open.v2",
                "identity": f"{OWNER}/open",
                "epoch": epoch,
                "timestamp": ts,
                "target_repo": TARGET_REPO,
                "file_count": dossier["summary"]["file_count"],
                "class_count": dossier["summary"]["class_count"],
                "function_count": dossier["summary"]["function_count"],
                "cid": cid,
            },
            indent=4,
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )

    s = dossier["summary"]
    readme = f"""# 🔬 BODHI OPEN v2.0 — TRẠM GIẢI PHẪU 5 TẦNG THỰC TẾ

> **Hợp đồng:** `bodhi.open.v2` | **Kỷ nguyên:** `#{epoch}` | **Cập nhật:** `{utc_str}`
> **Repo giải phẫu (Read-Only):** [`{OWNER}/{TARGET_REPO}`](https://github.com/{OWNER}/{TARGET_REPO}) (`@{commit_sha}`)

| Tầng Giải Phẫu | Kết Quả Đo Thực |
| :--- | :---: |
| **Tầng 2 — Thư mục** | `{s['directory_count']}` thư mục |
| **Tầng 3 — Tệp tin & SHA-256** | `{s['file_count']}` tệp (`{s['total_bytes']:,}` bytes) |
| **Tầng 4 — AST Classes** | `{s['class_count']}` class |
| **Tầng 5 — AST Functions** | `{s['function_count']}` hàm/method |

*Hồ sơ chi tiết lưu tại [`synapses/dissection_dossier.json`](synapses/dissection_dossier.json) và đồng bộ sang `/tmp/bodhi_dissector/*_out.json` cho trạm `tag`.*
"""
    Path("README.md").write_text(readme, encoding="utf-8", newline="\n")
    print(f"🔬 [OPEN v2.0] Giải phẫu xong {TARGET_REPO}@{commit_sha}: {s['directory_count']} dirs, {s['file_count']} files, {s['class_count']} classes, {s['function_count']} funcs.")
    return dossier


if __name__ == "__main__":
    main()
