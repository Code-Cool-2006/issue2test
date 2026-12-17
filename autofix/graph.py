"""Lightweight project graph builder (`graphify`): maps files, symbols, and internal import edges.

Injects a compact, token-budgeted map into the system prompt so small local models (e.g. Qwen3-4B)
know where symbols and dependencies live on Turn 1 without wasting turns reading files.
No terminal dependencies live here.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from pathlib import Path

from .policy import Policy

SKIP_DIRS = {
    ".git", ".autofix", "node_modules", "__pycache__", ".venv", "venv", "env", ".tox",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".idea", ".vscode", "dist", "build",
    ".vite", "out", "coverage",
}
CODE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
MAX_SCAN_BYTES = 300_000

_JS_FUNC_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", re.M
)
_JS_CLASS_RE = re.compile(r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)", re.M)
_JS_ARROW_RE = re.compile(
    r"^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>",
    re.M,
)
_JS_IMPORT_RE = re.compile(r"""(?:import\s+.*?\s+from\s+|require\s*\(\s*)['"]([^'"]+)['"]""")


def _iter_project_files(root: Path, policy: Policy | None = None) -> list[str]:
    files: list[str] = []
    if (root / ".git").exists() and shutil.which("git"):
        try:
            res = subprocess.run(
                ["git", "-c", "safe.directory=*", "ls-files", "--cached", "--others", "--exclude-standard"],
                cwd=root, capture_output=True, text=True, timeout=10,
            )
            if res.returncode == 0:
                files = [f for f in res.stdout.splitlines() if f]
        except Exception:
            files = []
    if not files:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for f in sorted(filenames):
                files.append((Path(dirpath) / f).relative_to(root).as_posix())

    out: list[str] = []
    for f in files:
        parts = f.split("/")
        if any(p in SKIP_DIRS for p in parts) or f.startswith(".autofix/"):
            continue
        if policy and policy.is_forbidden(f):
            continue
        name = parts[-1].lower()
        if name == ".env" or name.startswith(".env.") or name.endswith((".pem", ".key")) or name.startswith("id_rsa"):
            continue
        if (root / f).is_file():
            out.append(f)
    return sorted(set(out))


def _scan_python(text: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    imports: list[str] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return symbols, imports
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(f"{node.name}()")
        elif isinstance(node, ast.ClassDef):
            methods = [
                n.name for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.name.startswith("__")
            ][:4]
            symbols.append(f"{node.name}" + (f"[{','.join(methods)}]" if methods else ""))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            prefix = "." * node.level
            imports.append(prefix + node.module)
    return symbols, imports


def _scan_js(text: str) -> tuple[list[str], list[str]]:
    symbols: list[str] = []
    for pat in (_JS_CLASS_RE, _JS_FUNC_RE, _JS_ARROW_RE):
        for name in pat.findall(text):
            tag = f"{name}()" if pat is not _JS_CLASS_RE else name
            if tag not in symbols:
                symbols.append(tag)
    imports = _JS_IMPORT_RE.findall(text)
    return symbols, imports


def _resolve_import(src_rel: str, imp: str, all_set: set[str]) -> str | None:
    """Resolve a Python module or relative JS/TS import to a tracked project file path."""
    src_dir = Path(src_rel).parent
    candidates: list[str] = []

    if imp.startswith("."):
        # Relative JS/TS or Python import
        if "/" in imp or imp in (".", ".."):
            base = (src_dir / imp).as_posix()
            base = os.path.normpath(base).replace("\\", "/")
            candidates += [base, *(base + ext for ext in CODE_EXTS), *(f"{base}/index{ext}" for ext in CODE_EXTS)]
        else:
            dots = len(imp) - len(imp.lstrip("."))
            mod = imp.lstrip(".").replace(".", "/")
            anchor = src_dir
            for _ in range(max(0, dots - 1)):
                anchor = anchor.parent
            base = (anchor / mod).as_posix() if mod else anchor.as_posix()
            candidates += [f"{base}.py", f"{base}/__init__.py"]
    else:
        mod = imp.replace(".", "/")
        candidates += [f"{mod}.py", f"{mod}/__init__.py", f"src/{mod}.py"]

    for c in candidates:
        norm = os.path.normpath(c).replace("\\", "/").lstrip("./")
        if norm in all_set and norm != src_rel:
            return norm
    return None


def build_project_graph(
    root: Path,
    policy: Policy | None = None,
    max_prompt_chars: int = 1800,
) -> dict:
    """Scan the project and return {stats, nodes, edges, prompt_map, full_markdown}."""
    files = _iter_project_files(root, policy)
    all_set = set(files)
    nodes: dict[str, dict] = {}
    raw_imports: dict[str, list[str]] = {}

    for rel in files:
        full = root / rel
        ext = full.suffix.lower()
        if ext not in CODE_EXTS:
            continue
        try:
            if full.stat().st_size > MAX_SCAN_BYTES:
                continue
            text = full.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        lines = text.count("\n") + 1
        syms, imps = _scan_python(text) if ext == ".py" else _scan_js(text)
        nodes[rel] = {"lines": lines, "symbols": syms, "imports": [], "imported_by": []}
        raw_imports[rel] = imps

    edges: list[tuple[str, str]] = []
    for src, imps in raw_imports.items():
        for imp in imps:
            target = _resolve_import(src, imp, all_set)
            if target and target in nodes and target not in nodes[src]["imports"]:
                nodes[src]["imports"].append(target)
                nodes[target]["imported_by"].append(src)
                edges.append((src, target))

    # Rank nodes by connectivity (most central files first)
    ranked = sorted(
        nodes.keys(),
        key=lambda k: (-(len(nodes[k]["imported_by"]) * 2 + len(nodes[k]["imports"])), k),
    )

    # Compact prompt map capped at max_prompt_chars so 4B models stay fast
    header = (
        f"# Project graph ({len(files)} files, {len(nodes)} code modules, {len(edges)} internal links)\n"
        "Use this map to jump directly to the right file with read_file. Full map: read_doc('project-graph.md').\n"
    )
    prompt_lines = [header.rstrip()]
    total_chars = len(prompt_lines[0])
    omitted = 0
    for rel in ranked:
        info = nodes[rel]
        sym_str = ", ".join(info["symbols"][:6])
        if len(info["symbols"]) > 6:
            sym_str += f", +{len(info['symbols']) - 6}"
        imp_str = ", ".join(Path(t).name for t in info["imports"][:4])
        line = f"- {rel} ({info['lines']}L)"
        if sym_str:
            line += f": {sym_str}"
        if imp_str:
            line += f" -> [{imp_str}]"
        if total_chars + len(line) + 1 > max_prompt_chars:
            omitted += 1
            continue
        prompt_lines.append(line)
        total_chars += len(line) + 1
    if omitted:
        prompt_lines.append(f"... ({omitted} more code files; use list_files or read_doc('project-graph.md'))")
    prompt_map = "\n".join(prompt_lines)

    # Full Markdown report for .autofix/docs/project-graph.md & /graph
    md_parts = [
        f"# Project Graph Map: {root.name}",
        "",
        f"- **Total Project Files:** {len(files)}",
        f"- **Code Modules Indexed:** {len(nodes)}",
        f"- **Internal Dependency Edges:** {len(edges)}",
        "",
        "## Dependency Graph",
    ]
    if edges:
        md_parts += [f"- `{src}` → `{dst}`" for src, dst in sorted(edges)]
    else:
        md_parts.append("- *(no internal cross-file imports detected)*")

    md_parts += ["", "## Modules & Symbols"]
    for rel in ranked:
        info = nodes[rel]
        syms = ", ".join(f"`{s}`" for s in info["symbols"]) or "*(top-level script)*"
        deps = ", ".join(f"`{d}`" for d in info["imports"])
        used_by = ", ".join(f"`{u}`" for u in info["imported_by"])
        block = f"- **`{rel}`** ({info['lines']} lines): {syms}"
        if deps:
            block += f"\n  - imports: {deps}"
        if used_by:
            block += f"\n  - used by: {used_by}"
        md_parts.append(block)

    other_files = [f for f in files if f not in nodes]
    if other_files:
        md_parts += ["", "## Other Files", ", ".join(f"`{f}`" for f in other_files[:40])]
        if len(other_files) > 40:
            md_parts.append(f"*...and {len(other_files) - 40} more*")

    full_markdown = "\n".join(md_parts) + "\n"
    return {
        "stats": {"files": len(files), "modules": len(nodes), "edges": len(edges),
                  "symbols": sum(len(n["symbols"]) for n in nodes.values())},
        "nodes": nodes,
        "edges": edges,
        "prompt_map": prompt_map,
        "full_markdown": full_markdown,
    }


def write_project_graph_doc(root: Path, policy: Policy | None = None) -> dict:
    """Build the project graph and write `.autofix/docs/project-graph.md` if `.autofix/` exists."""
    graph = build_project_graph(root, policy=policy)
    autofix_dir = root / ".autofix"
    if autofix_dir.is_dir():
        docs_dir = autofix_dir / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        (docs_dir / "project-graph.md").write_text(graph["full_markdown"], encoding="utf-8")
    return graph
