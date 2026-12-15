"""Commits the result and, if allowed, opens a pull request on the fork."""
import json
import os
import stat
import urllib.error
import urllib.request

from .workspace import ToolError, sh

PREFIX = "docagent/"


class PublishRefused(Exception):
    pass


class PublishOutage(Exception):
    pass


def guard_target(cfg, branch):
    if cfg.target_repo.lower() in cfg.protected_repos:
        raise PublishRefused(f"{cfg.target_repo} is protected: the agent only publishes to your fork")
    if not branch.startswith(PREFIX) or branch == cfg.target_ref:
        raise PublishRefused(f"refusing to push to {branch}: only {PREFIX}* branches are allowed")


def check_access(cfg):
    """Finds an expired token or a wrong repo name. GitHub does not tell whether the token may write."""
    if "://" in cfg.target_repo or cfg.target_repo.startswith("/"):
        return
    guard_target(cfg, PREFIX)
    try:
        _api(cfg, "GET", f"/repos/{cfg.target_repo}")
    except PublishRefused as e:
        raise PublishRefused(f"GitHub does not accept GITHUB_TOKEN for {cfg.target_repo}. {e}") from e


def commit(trace, cfg, repo, branch, message, second_parent=None):
    who = {"GIT_AUTHOR_NAME": cfg.git_author_name, "GIT_AUTHOR_EMAIL": cfg.git_author_email,
           "GIT_COMMITTER_NAME": cfg.git_author_name, "GIT_COMMITTER_EMAIL": cfg.git_author_email}
    sh(trace, ["git", "checkout", "-q", "-B", branch], repo)
    sh(trace, ["git", "add", "-A"], repo)
    sh(trace, ["git", "commit", "-q", "-m", message], repo, env=who, name="git commit")
    sha = sh(trace, ["git", "rev-parse", "HEAD"], repo).strip()
    if second_parent:  # record that this also brings in the original repo's commits
        sha = sh(trace, ["git", "commit-tree", sha + "^{tree}", "-p", sha + "^", "-p", second_parent, "-m", message], repo, env=who).strip()
        sh(trace, ["git", "reset", "-q", "--hard", sha], repo)
    return sha


def push(trace, cfg, repo, branch, askpass):
    guard_target(cfg, branch)
    askpass.write_text('#!/bin/sh\ncase "$1" in Username*) echo x-access-token;; *) echo "$DOCAGENT_PUSH_TOKEN";; esac\n')
    askpass.chmod(stat.S_IRWXU)
    try:
        sh(trace, ["git", "push", "-q", "--force", cfg.clone_url, f"HEAD:refs/heads/{branch}"], repo, name="git push",
           env={"GIT_ASKPASS": str(askpass), "GIT_TERMINAL_PROMPT": "0", "DOCAGENT_PUSH_TOKEN": cfg.github_token})
    except ToolError as e:
        if "403" in str(e) or "Authentication failed" in str(e) or "denied" in str(e):
            raise PublishRefused(f"GitHub refused the push; check GITHUB_TOKEN. {e}") from e
        raise PublishOutage(str(e)) from e


def _api(cfg, method, path, body=None):
    req = urllib.request.Request("https://api.github.com" + path, json.dumps(body).encode() if body else None, method=method, headers={
        "Authorization": f"Bearer {cfg.github_token}", "Accept": "application/vnd.github+json", "User-Agent": "go-docs-agent"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        text = e.read().decode(errors="replace")[:400]
        raise (PublishOutage if e.code >= 500 or e.code == 429 else PublishRefused)(f"GitHub HTTP {e.code}: {text}") from e
    except OSError as e:
        raise PublishOutage(f"cannot reach GitHub: {e}") from e


def open_pr(trace, cfg, branch, title, body):
    """Opens the pull request inside the fork, or returns the existing one after a resume."""
    guard_target(cfg, branch)
    owner = cfg.target_repo.split("/")[0]
    found = _api(cfg, "GET", f"/repos/{cfg.target_repo}/pulls?state=all&head={owner}:{branch}")
    pr = found[0] if found else _api(cfg, "POST", f"/repos/{cfg.target_repo}/pulls", {"title": title, "head": branch, "base": cfg.target_ref, "body": body})
    trace("tool_call", "github pull request", url=pr["html_url"], reused=bool(found))
    return pr["html_url"]
