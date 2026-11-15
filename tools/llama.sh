#!/usr/bin/env bash
# tools/llama.sh -- tkoc llama: local LLM servers made from your models.
#
# A thin door into tools/llamakit/llamakit.py. Each server is a llama-server
# running as a systemd user service out of ~/Documents/Models/servers/<name>,
# so this runs as you and refuses root: as root, "your" models, servers and
# services would be root's.
#
# Nothing here touches the firewall. A server made for Odysseus
# (serve --docker) is reached only once `tkoc odysseus on` lets the Odysseus
# bridges in on its port; that stays the firewall toggle's job.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
LLAMAKIT="$SCRIPT_DIR/llamakit/llamakit.py"

if (( EUID == 0 )); then
  printf 'tkoc llama: run this as yourself, not root (servers are your own systemd user services)\n' >&2
  exit 1
fi
command -v python3 >/dev/null 2>&1 || { printf 'tkoc llama: python3 is required\n' >&2; exit 1; }

export LLAMAKIT_PROG="tkoc llama"
(( $# > 0 )) || set -- list
exec python3 "$LLAMAKIT" "$@"
