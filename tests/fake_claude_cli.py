#!/usr/bin/env python3
"""A stand-in for the `claude` CLI's sign-in commands, for account_login tests and the e2e.

Speaks the two commands the cockpit's sign-in drives, in the shape measured on CLI 2.1.332:

  auth status --json   JSON with loggedIn/authMethod/email/loginExpiresAt; exit 1 when signed out
  auth login --claudeai
                       prints the sign-in URL, then the prompt "Paste code here if prompted > "
                       WITHOUT a newline, reads one line from stdin:
                         a code starting with "good" -> writes credentials, "Login successful.", exit 0
                         anything else               -> "Couldn't log in: …", exit 1

Signed out = `<config>/.fake-signed-out` exists, or a credentials file with an empty
accessToken (what the real CLI leaves after a failed refresh). <config> is $CLAUDE_CONFIG_DIR,
else $HOME/.claude — the real CLI's resolution.

SAFETY: it writes ONLY inside $FAKE_CLAUDE_CLI_ROOT and refuses otherwise. A test that forgot to
isolate CLAUDE_CONFIG_DIR (an agent's shell exports the real one) must fail, not overwrite a
real subscription's credentials.

Knobs: FAKE_CLAUDE_URL_DELAY (seconds before the URL), FAKE_CLAUDE_NO_URL=1 (exit without one).
Every `auth login` run records the env keys it cared about in <config>/.fake-login-env.json.
"""
import json
import os
import sys
import time
from pathlib import Path


def _config_dir() -> Path:
    raw = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(raw) if raw else Path(os.environ.get("HOME", "/nonexistent")) / ".claude"


def _guard(cfg: Path) -> None:
    root = os.environ.get("FAKE_CLAUDE_CLI_ROOT")
    if not root:
        print("fake claude: FAKE_CLAUDE_CLI_ROOT is not set — refusing to touch anything", file=sys.stderr)
        sys.exit(97)
    try:
        cfg.resolve().relative_to(Path(root).resolve())
    except ValueError:
        print(f"fake claude: {cfg} is outside FAKE_CLAUDE_CLI_ROOT — refusing", file=sys.stderr)
        sys.exit(98)


def _signed_out(cfg: Path) -> bool:
    if (cfg / ".fake-signed-out").exists():
        return True
    creds = cfg / ".credentials.json"
    if creds.exists():
        try:
            oauth = json.loads(creds.read_text()).get("claudeAiOauth") or {}
        except Exception:
            return True
        return not oauth.get("accessToken")
    return False


def _email(cfg: Path) -> str:
    try:
        return (json.loads((cfg / ".claude.json").read_text()).get("oauthAccount") or {}).get("emailAddress") or ""
    except Exception:
        return ""


def cmd_status() -> int:
    cfg = _config_dir()
    out = _signed_out(cfg)
    print(json.dumps({
        "loggedIn": not out,
        "authMethod": "none" if out else "claude.ai",
        "apiProvider": "firstParty",
        "configDirectory": str(cfg),
        "loginExpiresAt": None if out else "2099-01-01T00:00:00.000Z",
        **({} if out else {"email": _email(cfg) or "fake@example.com"}),
    }, indent=2))
    return 1 if out else 0


def cmd_login() -> int:
    cfg = _config_dir()
    _guard(cfg)
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / ".fake-login-env.json").write_text(json.dumps({
        k: os.environ.get(k) for k in ("CLAUDE_CONFIG_DIR", "BROWSER", "ANTHROPIC_API_KEY",
                                       "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")
    }))
    delay = float(os.environ.get("FAKE_CLAUDE_URL_DELAY") or 0)
    if delay:
        time.sleep(delay)
    if os.environ.get("FAKE_CLAUDE_NO_URL") == "1":
        print("Error: something went wrong before the sign-in link", flush=True)
        return 1
    sys.stdout.write("Opening browser to sign in…\nIf the browser didn't open, visit:\n"
                     f"https://claude.ai/oauth/authorize?z-FAKE{os.getpid()}\n"
                     "Paste code here if prompted > ")
    sys.stdout.flush()
    line = sys.stdin.readline()
    code = line.strip()
    if not code.startswith("good"):
        sys.stdout.write("Couldn't log in: That code wasn't accepted. It may be incomplete, expired, "
                         "already used, or from an earlier sign-in attempt. Sign in again to get a new code.\n")
        sys.stdout.flush()
        return 1
    (cfg / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "fake-access-" + code[-6:], "refreshToken": "fake-refresh",
        "expiresAt": int((time.time() + 3600) * 1000), "subscriptionType": "max",
    }}))
    state_path = cfg / ".claude.json"
    try:
        state = json.loads(state_path.read_text())
    except Exception:
        state = {}
    state["oauthAccount"] = {"emailAddress": os.environ.get("FAKE_CLAUDE_EMAIL", "fake@example.com")}
    state_path.write_text(json.dumps(state))
    (cfg / ".fake-signed-out").unlink(missing_ok=True)
    sys.stdout.write("Login successful.\n")
    sys.stdout.flush()
    return 0


def main(argv: list) -> int:
    if argv[:2] == ["auth", "status"]:
        return cmd_status()
    if argv[:2] == ["auth", "login"]:
        return cmd_login()
    print(f"fake claude: unsupported command {argv!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
