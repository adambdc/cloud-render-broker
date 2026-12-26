#!/bin/sh
# Full fake 10-shot flow in a throwaway CRB_HOME. No network, no spend. Prints the status JSON.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
CRB_HOME=$(mktemp -d /tmp/crb-dry-run.XXXXXX)
trap 'rm -rf "$CRB_HOME"' EXIT
export CRB_HOME CRB_TEST_APPROVE=1
py="$root/.venv/bin/python"
[ -x "$py" ] || py=python3
crb() { "$py" "$root/scripts/crb" "$@"; }

job=$(crb plan "$root/examples/vertical-product-spot-10.json" --json |
  "$py" -c 'import json, sys; print(json.load(sys.stdin)["job"])')
{
  crb approve "$job" --cap 50
  crb run "$job"
  crb qa "$job"
  for n in 01 02 03 04 05 06 07 08 09 10; do crb review "$job" "s$n" pass; done
  delivery=$(crb package "$job" --final)
  find "$delivery" -type f | sort
} >&2
crb status "$job" --json
