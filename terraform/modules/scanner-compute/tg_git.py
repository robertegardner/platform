"""Commit the overrides CSVs to a dedicated branch (never main) via a deploy key.
platform-managed — terraform re-apply rewrites it. Pattern: rf-inventory's
/api/commit. The checkout lives under /var/lib/p25-archive/git (scanner-owned)."""
import os
import shutil
import subprocess

AUTHOR_NAME = "p25-archive"
AUTHOR_EMAIL = "p25-archive@scanner-compute.srvr"


def _env(key):
    env = dict(os.environ)
    if key:
        env["GIT_SSH_COMMAND"] = (f"ssh -i {key} -o IdentitiesOnly=yes"
                                  " -o StrictHostKeyChecking=accept-new")
    return env


def _git(repo, key, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          env=_env(key), timeout=60)


def commit_push(repo_dir, url, key, branch, files, message):
    if key and not os.path.exists(key):
        return False, f"no deploy key at {key} - generate it on .83 and add it to GitHub"
    if not os.path.isdir(os.path.join(repo_dir, ".git")):
        os.makedirs(repo_dir, exist_ok=True)
        for args in (("init", "-q"), ("remote", "add", "origin", url)):
            r = _git(repo_dir, key, *args)
            if r.returncode != 0:
                return False, f"git {args[0]} failed: {r.stderr.strip()}"
    r = _git(repo_dir, key, "fetch", "-q", "--depth", "1", "origin", branch)
    if r.returncode == 0:
        _git(repo_dir, key, "checkout", "-q", "-B", branch, "FETCH_HEAD")
    else:
        r = _git(repo_dir, key, "fetch", "-q", "--depth", "1", "origin", "main")
        if r.returncode != 0:
            return False, f"git fetch failed: {r.stderr.strip()}"
        _git(repo_dir, key, "checkout", "-q", "-B", branch, "FETCH_HEAD")
    rel = []
    for src, dst in files:
        target = os.path.join(repo_dir, dst)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(src, target)
        rel.append(dst)
    _git(repo_dir, key, "add", *rel)
    if not _git(repo_dir, key, "status", "--porcelain", *rel).stdout.strip():
        return True, "nothing to commit (already up to date)"
    c = _git(repo_dir, key, "-c", f"user.name={AUTHOR_NAME}", "-c", f"user.email={AUTHOR_EMAIL}",
             "commit", "-q", "-m", message, *rel)
    if c.returncode != 0:
        return False, f"git commit failed: {c.stderr.strip()}"
    p = _git(repo_dir, key, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    if p.returncode != 0:
        return False, f"committed, push failed: {p.stderr.strip()}"
    return True, f"committed + pushed to {branch}"
