#!/usr/bin/env bash
# `grok login --device-auth` / `grok logout` as the real CLI speaks (measured on 1.0.116, code to stderr).
# FAKE_GROK_LOGIN=ok|refuse decides what happens once $GROK_HOME/approve appears.
case "$1" in
  login)
    printf '\nTo sign in, open this URL in your browser:\n\n  https://accounts.x.ai/oauth2/device?user_code=ABCD-1234\n\nConfirm this code in your browser:\n\n  ABCD-1234\n' >&2
    while [ ! -e "$GROK_HOME/approve" ]; do sleep 0.05; done
    [ "$(cat "$GROK_HOME/approve")" = ok ] || { echo "error: the request was denied" >&2; exit 1; }
    printf '{"https://auth.x.ai::c":{"auth_mode":"oidc","email":"New@Example.com","coding_data_retention_opt_out":true}}' > "$GROK_HOME/auth.json" ;;
  logout) echo '{}' > "$GROK_HOME/auth.json" ;;
  *) echo "grok 1.0.46 (fake) [stable]" ;;
esac
