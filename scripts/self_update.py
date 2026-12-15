"""Pull the newest bot code from git and reinstall requirements when they changed.

Runs before the bot starts (docker-entrypoint.sh) and from the owner's /restart and
/gitpull commands. It does not import the `anibot` package, so it works even when the
current code is broken.

Where the settings come from, first match wins:
  repo:   GIT_REPO env, the `/git repo` value in MongoDB, the checkout's `origin` remote
  branch: GIT_BRANCH env, the `/git branch` value in MongoDB, "main"
  token:  GIT_TOKEN env, the `/git` token in MongoDB (only needed for private repos)

Exit codes: 0 = already up to date or skipped, 3 = new code was pulled, 1 = failed.
The token is passed to git through environment variables and is never printed.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import subprocess  # nosec B404  # runs git and pip with fixed argument lists
import sys
from pathlib import Path
from typing import NamedTuple

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UPDATED = 3

CONFIG_COLLECTION = "BOT_CONFIG"
GIT_DOC_ID = "git"
REQ_STAMP_NAME = ".anibot-requirements.sha256"
# Every commit this script checks out gets a ref under here, so it is never mistaken for local work.
BASELINE_EMAIL = "anibot@localhost"
BASELINE_SUBJECT = "Code from the Docker image"
DEPLOYED_REFS = "refs/anibot/deployed"
_GIT_TIMEOUT = 120
_GIT_LOCATION_VARS = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
     "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}
)
_PIP_TIMEOUT = 900


class UpdateError(Exception):
    """A step failed; the message is safe to show (it never holds the token)."""


def normalize_repo(value: str) -> str:
    """Turn `owner/name` into a GitHub HTTPS URL and reject URLs that embed credentials."""
    value = (value or "").strip()
    if not value:
        return ""
    if re.fullmatch(r"[\w.-]+/[\w.-]+", value):
        value = f"https://github.com/{value}"
    if not value.startswith("https://"):
        raise UpdateError("The repo must be an https:// URL or owner/name.")
    if "@" in value.split("/", 3)[2]:
        raise UpdateError("Do not put credentials in the repo URL. Set the token with /git instead.")
    if not value.endswith(".git"):
        value += ".git"
    return value


def _load_dotenv(repo_dir: Path) -> None:
    """Read .env the same way the bot does, when python-dotenv is installed."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(repo_dir / ".env")


def load_stored_git_config(db_url: str | None = None) -> dict:
    """Read the /git settings from MongoDB. Any failure means "nothing stored"."""
    db_url = db_url if db_url is not None else os.environ.get("DATABASE_URL", "").strip()
    if not db_url:
        return {}
    try:
        from pymongo import MongoClient
    except ImportError:
        return {}
    client = None
    try:
        client = MongoClient(db_url, serverSelectionTimeoutMS=8000, connectTimeoutMS=8000, socketTimeoutMS=15000)
        doc = client["anibot"][CONFIG_COLLECTION].find_one({"_id": GIT_DOC_ID}) or {}
    except Exception as exc:
        print(f"Could not read git settings from MongoDB ({type(exc).__name__}); using env only.")
        return {}
    finally:
        if client is not None:
            client.close()
    return {key: doc[key] for key in ("token", "repo", "branch") if doc.get(key)}


def git_auth_env(token: str) -> dict[str, str]:
    """Environment that makes git send the token as an HTTP header, without touching .git/config."""
    env = {"GIT_TERMINAL_PROMPT": "0"}
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(
            {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
                "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
            }
        )
    return env


class Updater:
    def __init__(self, repo_dir: Path, token: str | None = None, repo: str = "", branch: str = "main"):
        self.repo_dir = repo_dir
        self.token = token or ""
        self.repo = repo
        self.branch = branch or "main"
        # Inherited GIT_DIR / GIT_WORK_TREE and friends would point git at another repository.
        inherited = {key: value for key, value in os.environ.items() if key not in _GIT_LOCATION_VARS}
        self._env = {**inherited, **git_auth_env(self.token)}
        self.previous = ""

    def _scrub(self, text: str) -> str:
        if self.token:
            text = text.replace(self.token, "***")
        return text

    def git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(  # nosec B603 B607 # nosemgrep - git from PATH, no shell
                ["git", *args],
                cwd=self.repo_dir,
                env=self._env,
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UpdateError(f"git {args[0]} failed: {type(exc).__name__}") from None
        if check and result.returncode != 0:
            detail = self._scrub((result.stderr or result.stdout).strip())
            raise UpdateError(f"git {args[0]} failed: {detail}")
        return result

    def _head(self) -> str:
        result = self.git("rev-parse", "--verify", "-q", "HEAD", check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _origin_url(self) -> str:
        result = self.git("remote", "get-url", "origin", check=False)
        return result.stdout.strip() if result.returncode == 0 else ""

    def _prepare_repo(self) -> bool:
        """Make sure there is a git checkout with `origin` set. Returns True for a fresh one."""
        fresh = not (self.repo_dir / ".git").exists()
        if fresh:
            if not self.repo:
                raise UpdateError("No .git folder and no repo set. Use /git repo <owner/name> or GIT_REPO.")
            self.git("init", "-q")
            self.git("remote", "add", "origin", self.repo)
            return True
        if not self.repo:
            self.repo = self._origin_url()
            if not self.repo:
                raise UpdateError("No origin remote and no repo set. Use /git repo <owner/name>.")
        elif self._origin_url() != self.repo:
            if self._origin_url():
                self.git("remote", "set-url", "origin", self.repo)
            else:
                self.git("remote", "add", "origin", self.repo)
        return False

    def _check_branch(self) -> None:
        if self.git("check-ref-format", "--branch", self.branch, check=False).returncode != 0 or self.branch.startswith("-"):
            raise UpdateError(f"{self.branch!r} is not a valid branch name.")

    def _is_known_remote_commit(self, commit: str) -> bool:
        """True when `commit` is exactly a commit we fetched before, or our own image baseline."""
        result = self.git(
            "for-each-ref", "--points-at", commit, "--format=%(refname)", "refs/remotes/origin", DEPLOYED_REFS, check=False
        )
        return bool(result.stdout.strip()) or self._is_baseline(commit)

    def _is_baseline(self, commit: str) -> bool:
        """The root commit _commit_baseline makes, even if a crash kept its ref from being written."""
        info = self.git("log", "-1", "--format=%ae%x00%P%x00%s", commit, check=False).stdout.strip()
        return info == f"{BASELINE_EMAIL}\x00\x00{BASELINE_SUBJECT}"

    def _guard_dirty(self) -> None:
        dirty = self.git("status", "--porcelain", "--untracked-files=no").stdout.strip()
        if dirty:
            raise UpdateError("Tracked files have local changes, so the update was skipped:\n" + dirty)

    def _guard_local_work(self, old: str, new: str, old_was_fetched: bool) -> None:
        """Refuse to reset over commits that only exist here."""
        if old_was_fetched:
            return
        # In a shallow checkout an unknown ancestry also fails here, which is the safe answer.
        if self.git("merge-base", "--is-ancestor", old, new, check=False).returncode != 0:
            raise UpdateError(
                f"Local commit {old[:7]} is not part of origin/{self.branch}; not overwriting it."
            )

    def _commit_baseline(self) -> None:
        """Record the image's own code as a commit, so a failed first update can go back to it.

        Resetting from this commit to the fetched one also removes files the repo has since
        deleted, while files .gitignore covers (downloads, .env, sessions) stay untouched.
        """
        self.git("add", "-A")
        self.git(
            "-c", "user.name=anibot", "-c", f"user.email={BASELINE_EMAIL}",
            "commit", "-q", "--no-verify", "--allow-empty", "-m", BASELINE_SUBJECT,
        )
        baseline = self._head()
        self.git("update-ref", f"{DEPLOYED_REFS}/{baseline}", baseline)

    def _open_repo(self) -> tuple[bool, bool]:
        """Prepare the checkout; returns (fresh, shallow). A fresh one gets a baseline commit."""
        # No HEAD yet also counts as fresh: an earlier first run may have stopped after `git init`.
        fresh = self._prepare_repo() or not self._head()
        shallow = fresh or self.git("rev-parse", "--is-shallow-repository", check=False).stdout.strip() == "true"
        if fresh:
            self._commit_baseline()
        return fresh, shallow

    def _fetch_branch(self, shallow: bool) -> str:
        """Fetch origin/<branch> (only its tip when shallow) and return its commit."""
        fetch_args = ["fetch", "-q", "origin", f"+refs/heads/{self.branch}:refs/remotes/origin/{self.branch}"]
        if shallow:
            fetch_args[2:2] = ["--depth", "1"]
        self.git(*fetch_args)
        return self.git("rev-parse", f"refs/remotes/origin/{self.branch}").stdout.strip()

    def _check_out(self, old: str, new: str, fresh: bool) -> str:
        """Move to `new` and return the summary line."""
        self.git("reset", "-q", "--hard", new)
        self.git("update-ref", f"{DEPLOYED_REFS}/{new}", new)
        subject = self.git("log", "-1", "--format=%s", new, check=False).stdout.strip()
        moved = f"Checked out {new[:7]}" if fresh else f"Updated {old[:7]} -> {new[:7]}"
        return f"{moved} on {self.branch}: {subject}"

    def pull(self) -> tuple[bool, str]:
        """Fetch the branch and move to it. Returns (changed, summary)."""
        self._check_branch()  # before touching the repository, so a bad name changes nothing
        fresh, shallow = self._open_repo()
        old = self._head()
        self.previous = old
        has_local_code = bool(old) and not fresh
        if has_local_code:
            self._guard_dirty()  # before fetching, so a refused run leaves the refs as they were
        # Asked before fetching: afterwards origin/<branch> points at the new commit.
        old_was_fetched = has_local_code and self._is_known_remote_commit(old)
        new = self._fetch_branch(shallow)
        if old == new:
            return False, f"Already up to date ({new[:7]} on {self.branch})."
        if has_local_code:
            self._guard_local_work(old, new, old_was_fetched)
        return True, self._check_out(old, new, fresh)

    def rollback(self) -> str:
        """Go back to the commit from before pull(), e.g. when its requirements failed to install."""
        if not self.previous:
            return "No earlier commit to go back to; keeping the new code."
        self.git("reset", "-q", "--hard", self.previous)
        return f"Moved back to {self.previous[:7]} so the code matches the installed packages."


def requirements_stamp_path(repo_dir: Path) -> Path:
    venv = os.environ.get("VIRTUAL_ENV", "").strip()
    return Path(venv) / REQ_STAMP_NAME if venv else repo_dir / REQ_STAMP_NAME


def requirements_hash(repo_dir: Path) -> str:
    req = repo_dir / "requirements.txt"
    return hashlib.sha256(req.read_bytes()).hexdigest() if req.exists() else ""


class RunResult(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill proc and every process it started (pip's build workers too)."""
    victims = []
    try:
        import psutil

        victims = psutil.Process(proc.pid).children(recursive=True)
    except Exception:  # psutil missing or proc already gone: still kill the direct child
        victims = []
    proc.kill()
    for child in victims:
        with contextlib.suppress(Exception):  # already exited
            child.kill()


def run_in_group(cmd: list[str], cwd: Path, timeout: float) -> RunResult:
    """Run cmd; on timeout kill it and all its descendants, then re-raise.

    It stays in the updater's own process group, so the bot's outer timeout (killpg on the
    updater) stops a running pip as well.
    """
    proc = subprocess.Popen(  # nosec B603 # nosemgrep - fixed argument list, no shell
        cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        proc.communicate()
        raise
    return RunResult(proc.returncode, stdout, stderr)


def sync_requirements(repo_dir: Path, force: bool = False) -> tuple[bool, str]:
    """pip install requirements.txt when its hash differs from the last install, or when forced."""
    current = requirements_hash(repo_dir)
    if not current:
        return False, "No requirements.txt found."
    stamp = requirements_stamp_path(repo_dir)
    try:
        previous = stamp.read_text().strip()
    except OSError:
        previous = ""
    if previous == current and not force:
        return False, "Requirements unchanged."
    try:
        result = run_in_group(
            [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-q", "-r", "requirements.txt"],
            repo_dir,
            _PIP_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"pip install failed: {type(exc).__name__}") from None
    if result.returncode != 0:
        tail = "\n".join((result.stderr or result.stdout).strip().splitlines()[-15:])
        raise UpdateError(f"pip install failed:\n{tail}")
    try:
        stamp.write_text(current + "\n")
    except OSError:
        pass
    return True, "Requirements changed, reinstalled."


def resolve_settings(stored: dict) -> tuple[str, str, str]:
    token = os.environ.get("GIT_TOKEN", "").strip() or stored.get("token", "")
    repo = normalize_repo(os.environ.get("GIT_REPO", "").strip() or stored.get("repo", ""))
    branch = os.environ.get("GIT_BRANCH", "").strip() or stored.get("branch", "") or "main"
    return token, repo, branch


def _repo_dir(argv: list[str]) -> Path:
    """The checkout to update: the first argument, else the current directory."""
    return Path(argv[0]).resolve() if argv else Path.cwd()


def _auto_update_off() -> bool:
    return os.environ.get("AUTO_UPDATE", "true").strip().lower() in ("0", "false", "no", "off")


def _roll_back(updater: Updater, repo_dir: Path) -> None:
    """Return to the previous commit and its requirements after a failed install."""
    try:
        print(updater.rollback())
        # The failed install may have upgraded some packages already; reinstall the
        # old requirements so the environment matches the restored code again.
        sync_requirements(repo_dir, force=True)
        print("Reinstalled the previous requirements.")
    except UpdateError as rollback_exc:
        print(f"Rollback failed: {rollback_exc}")


def _pull(repo_dir: Path) -> tuple[Updater, bool] | None:
    """(updater, whether the code changed), or None after printing why the update failed."""
    try:
        token, repo, branch = resolve_settings(load_stored_git_config())
        updater = Updater(repo_dir, token, repo, branch)
        changed, summary = updater.pull()
        print(summary)
    except UpdateError as exc:
        print(f"Update failed: {exc}")
        return None
    return updater, changed


def main(argv: list[str] | None = None) -> int:
    repo_dir = _repo_dir(sys.argv[1:] if argv is None else argv)
    _load_dotenv(repo_dir)
    if _auto_update_off():
        print("AUTO_UPDATE is off; skipping the git pull.")
        return EXIT_OK
    pulled = _pull(repo_dir)
    if pulled is None:
        return EXIT_FAILED
    updater, changed = pulled
    try:
        # A failed install leaves the stamp alone, so the next run retries it; a retry that
        # installs counts as an update, so /gitpull restarts onto the matching packages.
        reinstalled, req_summary = sync_requirements(repo_dir)
        print(req_summary)
    except UpdateError as exc:
        print(f"Update failed: {exc}")
        if changed:
            _roll_back(updater, repo_dir)
        return EXIT_FAILED
    return EXIT_UPDATED if changed or reinstalled else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
