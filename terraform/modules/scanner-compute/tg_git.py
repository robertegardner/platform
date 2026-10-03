"""Commit the overrides CSVs to a dedicated branch (never main) via a deploy key.
platform-managed — terraform re-apply rewrites it. Pattern: rf-inventory's
/api/commit. The checkout lives under /var/lib/p25-archive/git (scanner-owned)."""
import os
import re
import shlex
import shutil
import subprocess

AUTHOR_NAME = "p25-archive"
AUTHOR_EMAIL = "p25-archive@scanner-compute.srvr"


def _env(key):
    env = dict(os.environ)
    if key:
        env["GIT_SSH_COMMAND"] = (f"ssh -i {shlex.quote(key)} -o IdentitiesOnly=yes"
                                  " -o StrictHostKeyChecking=accept-new")
    return env


def _git(repo, key, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          env=_env(key), timeout=60)


def _validate_branch(branch):
    """Validate branch name: no main/master, no leading -, must match [A-Za-z0-9._/-]+"""
    if branch in ("main", "master"):
        return f"refusing branch {branch} (use a feature branch)"
    if branch.startswith("-"):
        return f"refusing branch {branch} (starts with -)"
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", branch):
        return f"refusing branch {branch} (invalid characters)"
    return None


def _validate_dst(dst):
    """Reject absolute paths and .. components in destination paths."""
    if os.path.isabs(dst):
        return f"dst path {dst} must be relative"
    if ".." in dst.split(os.sep):
        return f"dst path {dst} contains .. component"
    return None


def commit_push(repo_dir, url, key, branch, files, message):
    try:
        # Validate branch name
        err = _validate_branch(branch)
        if err:
            return False, err

        # Validate destination paths
        for _, dst in files:
            err = _validate_dst(dst)
            if err:
                return False, err

        if key and not os.path.exists(key):
            return False, f"no deploy key at {key} - generate it on .83 and add it to GitHub"

        git_dir = os.path.join(repo_dir, ".git")
        if not os.path.isdir(git_dir):
            os.makedirs(repo_dir, exist_ok=True)
            for args in (("init", "-q"), ("remote", "add", "origin", url)):
                r = _git(repo_dir, key, *args)
                if r.returncode != 0:
                    return False, f"git {args[0]} failed: {r.stderr.strip()}"
        else:
            # Verify remote URL matches
            r = _git(repo_dir, key, "remote", "get-url", "origin")
            if r.returncode == 0 and r.stdout.strip() != url:
                return False, f"repo_dir origin mismatch: expected {url}, got {r.stdout.strip()}"

        # Fetch target branch
        r = _git(repo_dir, key, "fetch", "-q", "--depth", "1", "origin", f"refs/heads/{branch}")
        if r.returncode == 0:
            c = _git(repo_dir, key, "checkout", "-q", "-B", branch, "FETCH_HEAD")
            if c.returncode != 0:
                return False, f"git checkout failed: {c.stderr.strip()}"
        else:
            # Fallback to main
            r = _git(repo_dir, key, "fetch", "-q", "--depth", "1", "origin", "refs/heads/main")
            if r.returncode != 0:
                return False, f"git fetch failed: {r.stderr.strip()}"
            c = _git(repo_dir, key, "checkout", "-q", "-B", branch, "FETCH_HEAD")
            if c.returncode != 0:
                return False, f"git checkout failed: {c.stderr.strip()}"

        # Reset working tree to fetched tip (clear any stale state)
        _git(repo_dir, key, "reset", "-q", "--hard", "FETCH_HEAD")

        # Copy files and stage
        rel = []
        for src, dst in files:
            target = os.path.join(repo_dir, dst)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copyfile(src, target)
            rel.append(dst)
        _git(repo_dir, key, "add", *rel)

        # Check if there are changes to commit
        if not _git(repo_dir, key, "status", "--porcelain", *rel).stdout.strip():
            return True, "nothing to commit (already up to date)"

        # Commit
        c = _git(repo_dir, key, "-c", f"user.name={AUTHOR_NAME}", "-c", f"user.email={AUTHOR_EMAIL}",
                 "commit", "-q", "-m", message, *rel)
        if c.returncode != 0:
            return False, f"git commit failed: {c.stderr.strip()}"

        # Push
        p = _git(repo_dir, key, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
        if p.returncode != 0:
            return False, f"committed, push failed: {p.stderr.strip()}"
        return True, f"committed + pushed to {branch}"

    except subprocess.TimeoutExpired:
        return False, "git error: command timed out"
    except FileNotFoundError as e:
        return False, f"git error: {e}"
