#!/usr/bin/env bash
set -eu
IFS= read -r payload
printf '%s\n' "$payload" >> received.jsonl
case "$1" in
  allow) exit 0 ;;
  plain) printf '%s\n' 'Plain context.' ;;
  context) printf '%s\n' '{"hookSpecificOutput":{"additionalContext":"JSON context."}}' ;;
  exit2) printf '%s\n' 'Blocked by stderr.' >&2; exit 2 ;;
  json-block) printf '%s\n' '{"decision":"block","reason":"Blocked by JSON."}' ;;
  deny) printf '%s\n' '{"hookSpecificOutput":{"permissionDecision":"deny","permissionDecisionReason":"Tool denied."}}' ;;
  ask) printf '%s\n' '{"hookSpecificOutput":{"permissionDecision":"ask","permissionDecisionReason":"Approve this tool?"}}' ;;
  error) printf '%s\n' 'PRIVATE_FIXTURE_OUTPUT' >&2; exit 1 ;;
  timeout) (sleep 0.6; touch escaped-child) & wait ;;
  *) exit 64 ;;
esac
