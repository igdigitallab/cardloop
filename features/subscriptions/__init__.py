"""features/subscriptions — every subscription the cockpit can spend, in one window.

Claude, Codex and Grok each keep their logins their own way (accounts.py, codex_accounts.py, the
cockpit's GROK_HOME). This package gives the three one shape and one set of verbs: add, rename, sign in,
sign out, make default, turn off, remove.

IRON RULE (spec-068): core MUST NOT import this package at module top-level.
"""
from __future__ import annotations


def register(app, ctx: dict) -> None:  # type: ignore[type-arg]
    import functools

    import device_login
    from features.subscriptions import routes

    routes.add_routes(app)
    device_login.on_success = functools.partial(routes.after_change, ctx)
