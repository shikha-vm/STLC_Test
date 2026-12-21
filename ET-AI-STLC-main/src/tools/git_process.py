"""Host Git with a private, allowlisted configuration snapshot for each operation.

GIT_COMMON_DIR makes Git ignore the checkout's config. Objects and refs remain in
the retained checkout; executable/configuration inputs are never projected.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from src.security import SecurityPolicyError

SAFETY_OPTIONS = [
    "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
    "-c", "credential.helper=", "-c", "http.followRedirects=false",
    "-c", "http.sslVerify=true", "-c", "core.pager=cat",
    "-c", "diff.external=", "-c", "submodule.recurse=false",
    "-c", "maintenance.auto=false", "-c", "gc.auto=0",
    "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
    "-c", "protocol.file.allow=always", "-c", "diff.ignoreSubmodules=all",
    "-c", "status.submoduleSummary=false",
]
_SAFE_KEY = re.compile(
    r"core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|autocrlf|eol|safecrlf)|"
    r"user\.(?:name|email)|remote\.origin\.(?:url|pushurl|fetch)|branch\.[^\r\n]+\.(?:remote|merge|vscode-merge-base)",
    re.I,
)


def process_environment(authentication=None):
    environment = {key: value for key, value in os.environ.items() if key in {
        "PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE", "SSL_CERT_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    }}
    environment.update({"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
    # Adapter credentials may supply only runtime config pairs, never Git directories,
    # executable overrides, or the parent process's environment.
    for key, value in (authentication or {}).items():
        if key == "GIT_TERMINAL_PROMPT" or key == "GIT_CONFIG_COUNT" or re.fullmatch(r"GIT_CONFIG_(?:KEY|VALUE)_\d+", key):
            environment[key] = value
    return environment


@contextmanager
def trusted_environment(cwd: Path, authentication=None):
    cwd = Path(cwd).resolve()
    environment = process_environment(authentication)
    environment["GIT_CEILING_DIRECTORIES"] = str(cwd.parent)
    git_dir = cwd / ".git"
    if not git_dir.exists():
        yield environment
        return
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise SecurityPolicyError("Host Git requires a standalone checkout with a real .git directory")
    config = git_dir / "config"
    # Snapshot first. Concurrent edits to .git/config cannot change what Git later reads.
    try:
        descriptor = os.open(config, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise SecurityPolicyError("Git configuration must be a regular file")
            config_bytes = source.read(65537)
    except OSError as exc:
        raise SecurityPolicyError("Git configuration is missing or unsafe") from exc
    if len(config_bytes) > 65536:
        raise SecurityPolicyError("Repository Git configuration exceeds 64 KiB")
    with tempfile.TemporaryDirectory(prefix="stlc-git-", dir="/tmp") as temporary:
        common = Path(temporary)
        snapshot = common / "config"
        snapshot.write_bytes(config_bytes)
        parsed = subprocess.run(
            ["git", "config", "--file", str(snapshot), "--no-includes", "--null", "--list"],
            cwd=temporary, env=process_environment(), capture_output=True, check=True, text=True, timeout=10,
        ).stdout
        for entry in parsed.split("\0"):
            if not entry:
                continue
            key = entry.split("\n", 1)[0]
            if not _SAFE_KEY.fullmatch(key):
                raise SecurityPolicyError(f"Host Git rejected repository configuration key {key!r}; use plain checkout metadata")
        for name in ("objects", "refs", "logs"):
            source = git_dir / name
            if source.is_symlink():
                raise SecurityPolicyError("Symlinked Git metadata is not supported")
            source.mkdir(exist_ok=True)
            (common / name).symlink_to(source, target_is_directory=True)
        for name in ("HEAD", "index", "commondir", "config.worktree"):
            if (git_dir / name).is_symlink():
                raise SecurityPolicyError("Symlinked Git metadata is not supported")
        for name in ("refs", "logs"):
            if any(path.is_symlink() for path in (git_dir / name).rglob("*")):
                raise SecurityPolicyError("Symlinked Git metadata is not supported")
        if any((git_dir / "objects" / "info" / name).exists() for name in ("alternates", "http-alternates")):
            raise SecurityPolicyError("External Git object stores are not supported for host publication")
        for name in ("packed-refs", "shallow"):
            source = git_dir / name
            if source.is_symlink():
                raise SecurityPolicyError("Symlinked Git metadata is not supported")
            if source.exists():
                shutil.copyfile(source, common / name)
        environment.update({"GIT_DIR": str(git_dir), "GIT_COMMON_DIR": str(common), "GIT_WORK_TREE": str(cwd), "GIT_NO_REPLACE_OBJECTS": "1"})
        try:
            yield environment
        finally:
            # Git can atomically replace these files when fetching or packing refs.
            # Preserve those legitimate changes; never copy executable configuration back.
            for name in ("packed-refs", "shallow"):
                result, target = common / name, git_dir / name
                if target.is_symlink():
                    raise SecurityPolicyError("Git metadata changed to a symlink during execution")
                if result.exists():
                    shutil.copyfile(result, target)
                elif target.exists():
                    target.unlink()


def run_git(args, *, cwd, env=None, expected_remote_url=None, **kwargs):
    # Resolve credentials only after the private snapshot has been authorized.
    # A check in an earlier Git invocation cannot authorize this snapshot.
    with trusted_environment(Path(cwd)) as environment:
        if expected_remote_url is not None:
            if not expected_remote_url:
                raise SecurityPolicyError("Repository has no approved discovery URL")
            for arguments in (
                ["remote", "get-url", "--all", "origin"],
                ["remote", "get-url", "--push", "--all", "origin"],
            ):
                urls = subprocess.run(
                    ["git", *SAFETY_OPTIONS, *arguments], cwd=str(cwd),
                    env=environment, capture_output=True, text=True, check=True,
                    timeout=10,
                ).stdout.splitlines()
                if urls != [expected_remote_url]:
                    raise SecurityPolicyError("Repository remote no longer matches its approved discovery URL")
        authentication = env() if callable(env) else env
        environment.update(process_environment(authentication))
        command = ["git", *SAFETY_OPTIONS, *args]
        try:
            result = subprocess.run(command, cwd=str(cwd), env=environment, **kwargs)
        except subprocess.CalledProcessError as exc:
            if not _retry_git_auth(args, authentication, exc.stderr, environment):
                raise
            return subprocess.run(command, cwd=str(cwd), env=environment, **kwargs)
        if result.returncode and _retry_git_auth(args, authentication, getattr(result, "stderr", None), environment):
            return subprocess.run(command, cwd=str(cwd), env=environment, **kwargs)
        return result


def _retry_git_auth(args, authentication, stderr, environment):
    """Renew once for an explicit authentication failure; never retry generic pushes."""
    refresh = getattr(authentication, "refresh_after_rejection", None)
    if not args or args[0] not in {"clone", "fetch", "push", "ls-remote"} or not callable(refresh):
        return False
    message = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr or ""
    if re.search(r"(?:error:|HTTP[/\d. ]+)\s*403\b", message, re.I):
        return False
    if not re.search(r"fatal: Authentication failed for |requested URL returned error: 401\b", message, re.I):
        return False
    renewed = refresh()
    if renewed is None:
        return False
    environment.update(process_environment(renewed))
    return True
