"""A sandboxed git workspace and the code tools the agents use on it.

Safety rules enforced here, not left to the prompt:
  * every path is resolved inside the repository; '..' tricks and the .git folder are rejected,
  * the only command the agent can run is the service's configured test command, with a timeout,
  * the agent never commits or pushes: the pipeline does that after re-running the tests itself.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

from pydantic import BaseModel, Field

from vigil.config import ServiceConfig
from vigil.tools.base import Tool


class WorkspaceError(Exception):
    pass


class Workspace:
    def __init__(self, root: Path, service: ServiceConfig):
        self.root = root.resolve()
        self.service = service
        self.service_dir = (self.root / service.path).resolve()

    # -- lifecycle --------------------------------------------------------------------------------------
    @classmethod
    def clone(cls, url: str, dest: Path, branch: str, service: ServiceConfig,
              author_name: str, author_email: str) -> Workspace:
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git(["clone", "--quiet", "--depth", "50", "--branch", branch, url, str(dest)], cwd=dest.parent)
        _git(["config", "user.name", author_name], cwd=dest)
        _git(["config", "user.email", author_email], cwd=dest)
        return cls(dest, service)

    def git(self, *args: str, check: bool = True) -> str:
        return _git(list(args), cwd=self.root, check=check)

    def resolve(self, rel: str) -> Path:
        """Resolve a path given relative to the repo root or, as a convenience, to the service folder
        (tracebacks usually print service-relative paths like app/pricing.py)."""
        rel = rel.strip().lstrip("/") or "."
        primary = (self.root / rel).resolve()
        self._check_inside(primary)
        if primary.exists() or self.service.path in (".", ""):
            return primary
        alt = (self.service_dir / rel).resolve()
        self._check_inside(alt)
        if alt.exists():
            return alt
        # A new file: prefer the service folder unless the path already starts with it.
        if rel.startswith(self.service.path.rstrip("/") + "/") or not alt.parent.exists():
            return primary
        return alt

    def _check_inside(self, path: Path) -> None:
        if path != self.root and self.root not in path.parents:
            raise WorkspaceError("path escapes the repository")
        if ".git" in path.relative_to(self.root).parts:
            raise WorkspaceError("the .git folder is off limits")

    def rel(self, path: Path) -> str:
        return str(path.relative_to(self.root))

    # -- operations ---------------------------------------------------------------------------------------
    def run_tests(self, timeout: int = 300) -> tuple[bool, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("VIGIL_")}  # no secrets to tests
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            proc = subprocess.run(self.service.test_command, shell=True, cwd=self.service_dir, env=env,
                                  capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, f"Tests timed out after {timeout}s"
        output = (proc.stdout + proc.stderr).strip()
        return proc.returncode == 0, output

    def diff(self) -> str:
        self.git("add", "-A")
        return self.git("diff", "--cached")

    def changed_files(self) -> list[str]:
        self.git("add", "-A")
        out = self.git("diff", "--cached", "--name-only")
        return [ln for ln in out.splitlines() if ln.strip()]

    def reset_changes(self) -> None:
        self.git("reset", "--hard", "--quiet")
        self.git("clean", "-fdq")


def _git(args: list[str], cwd: Path, check: bool = True) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if check and proc.returncode != 0:
        msg = proc.stderr.strip()
        msg = re.sub(r"(://[^:/\s]+:)[^@/\s]+@", r"\1***@", msg)  # never echo a token
        raise WorkspaceError(f"git {' '.join(args[:2])} failed: {msg}")
    return proc.stdout


# ---------------------------------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------------------------------
class ListFilesArgs(BaseModel):
    path: str = Field(".", description="Folder relative to the repo root (or the service folder).")
    pattern: str | None = Field(None, description="Optional substring or glob-like filter, e.g. '.py'.")


class ReadFileArgs(BaseModel):
    path: str
    start_line: int = Field(1, ge=1)
    end_line: int | None = Field(None, description="Inclusive. Defaults to start_line + 299.")


class SearchCodeArgs(BaseModel):
    pattern: str = Field(description="Extended regex, as for 'git grep -E'.")
    path: str | None = Field(None, description="Limit the search to this folder.")


class GitLogArgs(BaseModel):
    path: str | None = None
    limit: int = Field(10, ge=1, le=50)


class GitShowArgs(BaseModel):
    commit: str
    path: str | None = None


class EditFileArgs(BaseModel):
    path: str
    old_text: str = Field(description="Exact text to replace; must occur exactly once in the file.")
    new_text: str


class WriteFileArgs(BaseModel):
    path: str
    content: str = Field(description="Full file content. Use for new files (e.g. a regression test).")


class NoArgs(BaseModel):
    pass


def read_only_code_tools(ws: Workspace) -> list[Tool]:
    def list_files(a: ListFilesArgs) -> str:
        base = ws.resolve(a.path)
        files = ws.git("ls-files", "--", ws.rel(base) if base != ws.root else ".").splitlines()
        if a.pattern:
            pat = a.pattern.replace("*", "")
            files = [f for f in files if pat in f]
        more = f"\n... and {len(files) - 300} more" if len(files) > 300 else ""
        return "\n".join(files[:300]) + more if files else "No files."

    def read_file(a: ReadFileArgs) -> str:
        path = ws.resolve(a.path)
        if not path.is_file():
            return f"Not a file: {a.path}"
        lines = path.read_text(errors="replace").splitlines()
        end = min(a.end_line or a.start_line + 299, len(lines))
        body = "\n".join(f"{i:4d}  {lines[i - 1]}" for i in range(a.start_line, end + 1))
        return f"{ws.rel(path)} (lines {a.start_line}-{end} of {len(lines)}):\n{body}"

    def search_code(a: SearchCodeArgs) -> str:
        args = ["grep", "-n", "-E", "-I", "--max-count", "20", a.pattern]
        if a.path:
            args += ["--", ws.rel(ws.resolve(a.path))]
        out = ws.git(*args, check=False).strip().splitlines()
        return "\n".join(out[:80]) + (f"\n... {len(out) - 80} more" if len(out) > 80 else "") if out else "No matches."

    def git_log(a: GitLogArgs) -> str:
        args = ["log", f"-{a.limit}", "--date=iso", "--pretty=format:%h %ad %an%n    %s", "--stat=100"]
        if a.path:
            args += ["--", ws.rel(ws.resolve(a.path))]
        return ws.git(*args, check=False) or "No commits."

    def git_show(a: GitShowArgs) -> str:
        if not re.fullmatch(r"[0-9a-fA-F]{4,40}|HEAD(~\d+)?", a.commit):
            return "ERROR: commit must be a hash or HEAD~N"
        args = ["show", "--stat", "--patch", a.commit]
        if a.path:
            args += ["--", ws.rel(ws.resolve(a.path))]
        return ws.git(*args, check=False)

    return [
        Tool("list_files", "List tracked files under a folder.", ListFilesArgs, list_files),
        Tool("read_file", "Read a file with line numbers (300 lines per call).", ReadFileArgs, read_file),
        Tool("search_code", "Search the repository with a regex (git grep).", SearchCodeArgs, search_code),
        Tool("git_log", "Recent commits, optionally for one path, with changed files.", GitLogArgs, git_log),
        Tool("git_show", "Show a commit's diff, optionally limited to one path.", GitShowArgs, git_show),
    ]


def write_code_tools(ws: Workspace) -> list[Tool]:
    def edit_file(a: EditFileArgs) -> str:
        path = ws.resolve(a.path)
        if not path.is_file():
            return f"ERROR: {a.path} does not exist (use write_file for new files)"
        text = path.read_text()
        count = text.count(a.old_text)
        if count != 1:
            return f"ERROR: old_text found {count} times in {ws.rel(path)}; it must match exactly once."
        path.write_text(text.replace(a.old_text, a.new_text))
        return f"Edited {ws.rel(path)}."

    def write_file(a: WriteFileArgs) -> str:
        path = ws.resolve(a.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        path.write_text(a.content)
        return f"{'Overwrote' if existed else 'Created'} {ws.rel(path)} ({len(a.content.splitlines())} lines)."

    def run_tests(_: NoArgs) -> str:
        ok, output = ws.run_tests()
        tail = "\n".join(output.splitlines()[-60:])
        return f"{'PASSED' if ok else 'FAILED'} ({ws.service.test_command})\n{tail}"

    def show_diff(_: NoArgs) -> str:
        return ws.diff() or "No changes yet."

    return [
        Tool("edit_file", "Replace one exact, unique snippet in an existing file.", EditFileArgs, edit_file),
        Tool("write_file", "Create (or fully overwrite) a file.", WriteFileArgs, write_file),
        Tool("run_tests", "Run the service's test suite and return the result.", NoArgs, run_tests),
        Tool("show_diff", "Show all changes made so far.", NoArgs, show_diff),
    ]
