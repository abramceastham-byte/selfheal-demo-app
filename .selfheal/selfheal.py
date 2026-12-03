"""Helper for the self-heal GitHub workflow. Installed by the self-healing tool; do not edit.

  python .selfheal/selfheal.py config   # print config as GITHUB_OUTPUT lines
  python .selfheal/selfheal.py prompt   # print the agent prompt (reads ERROR_TITLE, STACK_TRACE)
  python .selfheal/selfheal.py check    # fail if the agent's changes break the rules
  python .selfheal/selfheal.py notify   # Discord message (reads JOB_STATUS, PR_URL, RUN_URL)
"""
import fnmatch
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

CONFIG = Path(".selfheal/config.yml")
RULES = Path(".selfheal/rules.md")

LANGUAGES = {
    "python": {
        "language_version": "3.12",
        "install_command": "pip install -r requirements.txt pytest",
        "test_command": "pytest",
        "test_paths": ["tests/*", "test/*", "*test_*.py", "*_test.py"],
    },
    "node": {
        "language_version": "22",
        "install_command": "npm ci",
        "test_command": "npm test",
        "test_paths": ["*.test.*", "*.spec.*", "*__tests__/*", "test/*", "tests/*"],
    },
    "java": {
        "language_version": "21",
        "install_command": "",
        "test_command": "mvn -B test",
        "test_paths": ["src/test/*"],
    },
}
AGENT_MODELS = {"gemini": "gemini-3.5-flash-lite", "claude-code": "claude-opus-5-5"}
COMMON = {
    "mode": "approval",
    "max_attempts_per_bug": 3,
    "agent": "gemini",
    "protected_files": [".github/workflows/**", ".selfheal/**", ".env*"],
}
# Files agents leave behind; never part of a fix.
ARTIFACTS = [".gemini/*", "gemini-artifacts/*", "gha-creds-*.json", ".claude/*"]
OUTPUT_KEYS = ["language", "language_version", "install_command", "test_command", "agent", "agent_model", "mode"]


def with_defaults(raw: dict) -> dict:
    lang = raw.get("language", "python")
    if lang not in LANGUAGES:
        raise ValueError(f"unknown language {lang!r}; use one of {', '.join(LANGUAGES)}")
    cfg = {**COMMON, **LANGUAGES[lang], **{k: v for k, v in raw.items() if v is not None}}
    if cfg["agent"] not in AGENT_MODELS:
        raise ValueError(f"unknown agent {cfg['agent']!r}; use one of {', '.join(AGENT_MODELS)}")
    cfg["agent_model"] = cfg.get("agent_model") or AGENT_MODELS[cfg["agent"]]
    for key in ("language_version", "install_command", "test_command"):
        cfg[key] = str(cfg[key] or "")
    return cfg


def load_config(path=CONFIG) -> dict:
    import yaml  # installed by the workflow

    return with_defaults(yaml.safe_load(Path(path).read_text()) or {})


def github_outputs(cfg: dict) -> list[str]:
    return [f"{k}={' '.join(str(cfg[k]).split())}" for k in OUTPUT_KEYS]


def build_prompt(cfg: dict, title: str, details: str, rules: str) -> str:
    protected = "\n".join(f"- {p}" for p in cfg["protected_files"])
    tests = ", ".join(cfg["test_paths"])
    return f"""A production error was reported in this {cfg['language']} app.

Error: {title}
Details:
{details}

Fix it:
1. Write a test that reproduces the error and fails. Put it where tests live in this repo (matching one of: {tests}).
2. Make the smallest code change that makes the test pass.
3. Run `{cfg['test_command']}`. Every test must pass.

Rules from this repo:
{rules}

Never edit these files:
{protected}

When done, reply with a short plain-language summary for a pull request: what was wrong, what you changed, and the test you added.
"""


def git_changed_files(cwd=None) -> list[str]:
    out = subprocess.run(["git", "status", "--porcelain", "-z", "--untracked-files=all"],
                         capture_output=True, text=True, check=True, cwd=cwd).stdout
    files, entries = [], iter(out.split("\0"))
    for entry in entries:
        if len(entry) <= 3:
            continue
        files.append(entry[3:])
        if entry[0] in "RC":  # renames/copies are followed by the original path
            files.append(next(entries, ""))
    return [f for f in files if f]


def changed_code(files: list[str]) -> list[str]:
    return [f for f in files if not any(fnmatch.fnmatch(f, p) for p in ARTIFACTS)]


def check(files: list[str], cfg: dict) -> list[str]:
    files = changed_code(files)
    if not files:
        return ["agent made no changes"]
    problems = [f"protected file changed: {f}" for f in files
                if any(fnmatch.fnmatch(f, p) for p in cfg["protected_files"])]
    if not any(fnmatch.fnmatch(f, p) for f in files for p in cfg["test_paths"]):
        problems.append("no test file added or changed")
    return problems


def notify_message(status: str, title: str, pr_url: str, run_url: str, mode: str) -> str:
    if status == "success" and pr_url:
        if mode == "auto-deploy":
            return f"Fixed **{title}**. The fix passed its tests and was merged, so it is deploying now: {pr_url}"
        return f"A fix for **{title}** is ready for review: {pr_url}"
    return f"Self-heal could not fix **{title}**. Logs: {run_url}"


def post_json(url: str, body: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "self-heal"})
    urllib.request.urlopen(req, timeout=10).close()


def send_discord(webhook_url: str, message: str) -> None:
    if webhook_url:
        post_json(webhook_url, {"content": message[:2000]})


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd == "config":
        print("\n".join(github_outputs(load_config())))
    elif cmd == "prompt":
        rules = RULES.read_text() if RULES.exists() else ""
        print(build_prompt(load_config(), os.environ.get("ERROR_TITLE", ""),
                           os.environ.get("STACK_TRACE", ""), rules))
    elif cmd == "check":
        problems = check(git_changed_files(), load_config())
        for p in problems:
            print(f"::error::{p}")
        return 1 if problems else 0
    elif cmd == "notify":
        message = notify_message(os.environ.get("JOB_STATUS", ""), os.environ.get("ERROR_TITLE", ""),
                                 os.environ.get("PR_URL", ""), os.environ.get("RUN_URL", ""),
                                 os.environ.get("MODE", "approval"))
        try:
            send_discord(os.environ.get("DISCORD_WEBHOOK_URL", ""), message)
        except Exception as exc:  # a failed notification must not fail the run
            print(f"::warning::Discord notification failed: {exc}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
