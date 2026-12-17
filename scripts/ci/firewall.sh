#!/usr/bin/env bash
# The database firewall rule for one pipeline run.
#
#   bash scripts/ci/firewall.sh cleanup   remove rules that earlier runs left
#   bash scripts/ci/firewall.sh open      allow this runner's public IP
#   bash scripts/ci/firewall.sh close     remove this run's rule, and wait
#                                         until Azure no longer lists it
#
# Needs an `az` that is already signed in.
set -euo pipefail

: "${FIREWALL_RULES_URL:?FIREWALL_RULES_URL is not set}"
: "${FIREWALL_API_VERSION:?FIREWALL_API_VERSION is not set}"
: "${RULE_NAME:?RULE_NAME is not set}"

IP_LOOKUP_URL="${IP_LOOKUP_URL:-https://api.ipify.org}"
POLL_SECONDS="${FIREWALL_POLL_SECONDS:-15}"
# 35 tries x 15 s is about 9 minutes of waiting, plus the az calls: about 10
# minutes. That is under the 15 minute step timeout, so the ::error:: below
# is printed before GitHub stops the step.
POLL_TRIES="${FIREWALL_POLL_TRIES:-35}"

rules_url() {
  printf '%s%s?api-version=%s' "$FIREWALL_RULES_URL" "${1:+/$1}" "$FIREWALL_API_VERSION"
}

# Best effort: this never fails the run.
cleanup() {
  local names name
  if ! names=$(az rest --method get --url "$(rules_url)" \
    --query "value[?starts_with(name,'gha-')].name" --output tsv); then
    echo "::warning::Could not list the old firewall rules; skipping the clean-up."
    return 0
  fi
  while IFS= read -r name; do
    name="${name%$'\r'}"
    [ -n "$name" ] || continue
    echo "Removing stale rule $name"
    if ! az rest --method delete --url "$(rules_url "$name")" --output none; then
      echo "::warning::Could not remove the old firewall rule $name."
    fi
  done <<<"$names"
  return 0
}

open_rule() {
  local ip body
  if ! ip=$(curl -fsS -m 10 --retry 3 "$IP_LOOKUP_URL"); then
    echo "::error::Could not look up the runner's public IP address."
    return 1
  fi
  # Check the reply before it is printed anywhere. A bad reply is never echoed.
  if ! python3 -I -c '
import ipaddress, sys
try:
    a = ipaddress.IPv4Address(sys.argv[1])
except ValueError:
    sys.exit(1)
sys.exit(0 if a.is_global and not a.is_multicast else 1)
' "$ip" 2>/dev/null; then
    echo "::error::The IP lookup did not return a public IPv4 address. Re-run the workflow."
    return 1
  fi
  echo "::add-mask::$ip"
  body=$(jq -nc --arg ip "$ip" '{properties:{startIpAddress:$ip,endIpAddress:$ip}}')
  if ! az rest --method put --url "$(rules_url "$RULE_NAME")" --body "$body" --output none; then
    echo "::error::Could not open the database firewall."
    return 1
  fi
}

# Azure deletes a firewall rule asynchronously, so ask until it is gone.
close_rule() {
  local try names
  for ((try = 1; try <= POLL_TRIES; try++)); do
    # A failed list call never counts as "gone".
    if names=$(az rest --method get --url "$(rules_url)" --query "value[].name" --output tsv); then
      if ! grep -Fxq -- "$RULE_NAME" <<<"$names"; then
        echo "The firewall rule is gone."
        return 0
      fi
    fi
    az rest --method delete --url "$(rules_url "$RULE_NAME")" --output none || true
    if ((try < POLL_TRIES)); then
      sleep "$POLL_SECONDS"
    fi
  done
  echo "::error::The database firewall rule is probably still open. See docs/RUNBOOK.md, 'Close the database firewall is red'."
  return 1
}

case "${1:-}" in
  cleanup) cleanup ;;
  open) open_rule ;;
  close) close_rule ;;
  *)
    echo "usage: bash scripts/ci/firewall.sh cleanup|open|close" >&2
    exit 2
    ;;
esac
