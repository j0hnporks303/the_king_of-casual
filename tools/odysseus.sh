#!/usr/bin/env bash
# tools/odysseus.sh -- switch Odysseus, the self-hosted AI workspace, on or off.
#
# Odysseus runs as a Docker Compose stack. The forward chain blocks every
# Docker bridge by default (the VM guard in config/firewall/tkoc.nft), which is
# why its image build timed out on DNS. `tkoc vm net on` would fix that by
# letting every VM and container out. This opens a narrower way through, for
# Odysseus only:
#
#   on   docker0 and the Odysseus compose network's bridges may reach out, and
#        may call the model servers on this machine (Ollama, llamakit's
#        llama-servers) on their TCP ports only; then the stack is created and
#        started
#   off  both ways are closed again, live connections included, then the stack
#        is stopped
#
# The firewall half rewrites the two marked blocks in /etc/nftables/tkoc.nft
# (forward and input chains) and reloads it, so it survives a reboot.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
# shellcheck source=../stages/lib/common.sh
source "$REPO_ROOT/stages/lib/common.sh"
# shellcheck source=../stages/lib/state.sh
source "$REPO_ROOT/stages/lib/state.sh"

LIVE_NFT="${TKOC_TEST_ROOT:-}/etc/nftables/tkoc.nft"
BEGIN_MARKER='# TKOC_ODYSSEUS_BEGIN'
END_MARKER='# TKOC_ODYSSEUS_END'
HOST_BEGIN='# TKOC_ODYSSEUS_HOST_BEGIN'
HOST_END='# TKOC_ODYSSEUS_HOST_END'
OFF_PREFIX='# TKOC_ODYSSEUS_OFF:'
COMPOSE_FILES=(compose.yaml compose.yml docker-compose.yaml docker-compose.yml)
# Model servers Odysseus may call on this machine when nothing else is said:
# Ollama. llamakit adds the llama-servers it runs for containers.
DEFAULT_MODEL_PORTS=(11434)

usage() {
  cat <<'HELP'
odysseus -- let the Odysseus Docker stack reach the network and run, or not

Usage:
  tkoc odysseus on [--build] [--dir PATH] [--models PORTS]
                                            Open its network, then start it
  tkoc odysseus off [--dir PATH]            Close its network, then stop it
  tkoc odysseus status [--dir PATH]         Show both halves
  tkoc odysseus net on|off|status           The firewall half only

On lets docker0 (image builds run on it) and the Odysseus compose network's
bridges open connections out and get the replies. Nothing can open a connection
in to them, so a port published to the LAN stays unreachable. The default
127.0.0.1 ports still work from this machine. Every other VM and container
bridge stays blocked; `tkoc vm net on` is the switch for those.

The stack is created before it starts, so its network exists and is allowed
before any container runs. --build rebuilds the image first. Off closes the
network first, cutting live connections, then runs `docker compose stop`.
Containers, volumes and ./data are kept, and with restart: unless-stopped the
stack stays down across reboots.

The checkout is --dir, else $TKOC_ODYSSEUS_DIR, else wherever the existing
Odysseus containers were started from, else an odysseus folder next to this
checkout or in your home. docker compose runs there as you, so its .env applies,
COMPOSE_FILE overlays (the GPU ones, for example) included.

On also lets those bridges call model servers on this machine, on the listed
TCP ports only: Ollama's 11434, plus every port `tkoc llama ports` reports (the
llama-servers made for containers with `tkoc llama serve NAME --docker`).
--models 8081,11434 names the ports instead. The LAN gets none of this, and a
model server still has to listen beyond 127.0.0.1. In Odysseus, add it as
http://host.docker.internal:PORT/v1. Run on again after adding a server.

Bridges are allowed by name. If the compose network is recreated (docker compose
down, then up), run on again; status warns until you do. Re-applying a firewall
tier turns the network half off.
HELP
}

# ── Docker, as the person who ran tkoc ──────────────────────────

# Under sudo, run Docker as the invoking user rather than root, the same way
# vm-net runs VBoxManage. Files compose creates in the checkout then stay yours.
docker_as_user() {
  if (( EUID == 0 )) && [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
    sudo -u "$SUDO_USER" -H docker "$@"
  else
    docker "$@"
  fi
}

invoking_home() {
  if (( EUID == 0 )) && [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
    getent passwd "$SUDO_USER" | cut -d: -f6
  else
    printf '%s' "$HOME"
  fi
}

# A sandboxed run must never touch the real Docker daemon. The test suite
# opts in with a fake one.
docker_enabled() { [[ -z "${TKOC_TEST_ROOT:-}" || "${TKOC_TEST_DOCKER:-}" == enabled ]]; }

docker_ready() {
  docker_enabled && command -v docker >/dev/null 2>&1 \
    && docker_as_user info --format '{{.ServerVersion}}' >/dev/null 2>&1
}

require_docker() {
  command -v docker >/dev/null 2>&1 || die "docker is not installed"
  local err
  if ! err="$(docker_as_user info --format '{{.ServerVersion}}' 2>&1 >/dev/null)"; then
    printf '%s\n' "$err" >&2
    die "cannot reach the Docker daemon (is docker running, and are you in the docker group?)"
  fi
  docker_as_user compose version >/dev/null 2>&1 \
    || die "the Docker Compose plugin is missing (on Fedora: sudo dnf install docker-compose)"
}

# ── Finding the checkout ────────────────────────────────────────

ODY_DIR_FLAG=""
ODY_DIR=""
PROJECT=""

compose_file_in() {
  local f
  for f in "${COMPOSE_FILES[@]}"; do
    [[ -f "$1/$f" ]] && { printf '%s' "$1/$f"; return 0; }
  done
  return 1
}

# Only for folders that were guessed. A folder that was named is trusted.
looks_like_odysseus() {
  local file
  file="$(compose_file_in "$1")" || return 1
  grep -qE '^[[:space:]]+odysseus:[[:space:]]*$' "$file"
}

resolve_dir() {
  local named="" source="" candidate
  if [[ -n "$ODY_DIR_FLAG" ]]; then
    named="$ODY_DIR_FLAG" source="--dir"
  elif [[ -n "${TKOC_ODYSSEUS_DIR:-}" ]]; then
    named="$TKOC_ODYSSEUS_DIR" source="TKOC_ODYSSEUS_DIR"
  fi
  if [[ -n "$named" ]]; then
    [[ -d "$named" ]] || die "$source: no such directory: $named"
    compose_file_in "$named" >/dev/null || die "$source: no compose file in $named"
    ODY_DIR="$(cd -- "$named" && pwd -P)"
    return 0
  fi

  # Compose labels every container with the folder it was started from.
  local -a found=() seen=()
  if docker_ready; then
    mapfile -t seen < <(docker_as_user ps -a --filter label=com.docker.compose.service=odysseus \
      --format '{{.Label "com.docker.compose.project.working_dir"}}' 2>/dev/null | sort -u)
    for candidate in "${seen[@]}"; do
      [[ -n "$candidate" ]] && compose_file_in "$candidate" >/dev/null && found+=("$candidate")
    done
  fi
  if (( ${#found[@]} > 1 )); then
    die "Odysseus containers exist from more than one checkout (${found[*]}); choose one with --dir"
  fi
  if (( ${#found[@]} == 1 )); then
    ODY_DIR="${found[0]}"
    return 0
  fi

  for candidate in "$REPO_ROOT/../odysseus" "$(invoking_home)/odysseus"; do
    if looks_like_odysseus "$candidate"; then
      ODY_DIR="$(cd -- "$candidate" && pwd -P)"
      return 0
    fi
  done
  return 1
}

require_dir() {
  resolve_dir || die "no Odysseus checkout found; pass --dir PATH or set TKOC_ODYSSEUS_DIR"
}

compose() { ( cd -- "$ODY_DIR" && docker_as_user compose "$@" ); }

# The project name is what compose labels the stack's networks with. The
# configuration is only read for its name: line, never printed, since .env
# values (API keys among them) are resolved into it.
load_project() {
  local out
  if ! out="$(compose config 2>/dev/null)"; then
    compose config >/dev/null || true
    die "docker compose could not read the project in $ODY_DIR"
  fi
  PROJECT="$(awk '/^name:/ && !n { n = $2 } END { print n }' <<<"$out")"
  [[ "$PROJECT" =~ ^[a-z0-9][a-z0-9_-]*$ ]] \
    || die "could not tell the compose project name in $ODY_DIR"
}

# ── Model ports ─────────────────────────────────────────────────

MODELS_FLAG=""
MODEL_PORTS=()

# The ports of the llama-servers llamakit (tkoc llama) runs for containers, one
# per line. It runs as the invoking user, never as root. TKOC_LLAMAKIT names
# another llamakit; a sandboxed run asks only that one, never the real tool.
llamakit_ports() {
  local bin="${TKOC_LLAMAKIT:-}"
  if [[ -z "$bin" ]]; then
    [[ -z "${TKOC_TEST_ROOT:-}" ]] || return 0
    bin="$REPO_ROOT/tools/llamakit/llamakit.py"
  fi
  [[ -x "$bin" ]] || return 0
  if (( EUID == 0 )) && [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
    sudo -u "$SUDO_USER" -H "$bin" ports 2>/dev/null || true
  else
    "$bin" ports 2>/dev/null || true
  fi
}

valid_port() { [[ "$1" =~ ^[0-9]{1,5}$ ]] && (( 10#$1 >= 1 && 10#$1 <= 65535 )); }

# --models, else Ollama's port plus llamakit's.
load_model_ports() {
  local p
  local -a raw=() out=()
  if [[ -n "$MODELS_FLAG" ]]; then
    read -r -a raw <<<"${MODELS_FLAG//,/ }"
  else
    raw=("${DEFAULT_MODEL_PORTS[@]}")
    while read -r p; do raw+=("$p"); done < <(llamakit_ports)
  fi
  for p in "${raw[@]}"; do
    [[ -n "$p" ]] || continue
    valid_port "$p" || die "not a TCP port: $p (from ${MODELS_FLAG:+--models}${MODELS_FLAG:-llamakit ports})"
    out+=("$((10#$p))")
  done
  (( ${#out[@]} > 0 )) || die "--models needs at least one port"
  mapfile -t MODEL_PORTS < <(printf '%s\n' "${out[@]}" | sort -nu)
}

join_ports() { local IFS=,; printf '%s' "$*" | sed 's/,/, /g'; }

# ── Bridges ─────────────────────────────────────────────────────

BRIDGES=()

valid_bridge() { [[ "$1" =~ ^[A-Za-z0-9_.-]{1,15}$ ]]; }

# A bridge network's interface is the name its options set, else
# br-<first 12 characters of the network id>.
# shellcheck disable=SC2016  # a Go template for docker, not shell
BRIDGE_NAME_FORMAT='{{.Id}} {{range $k, $v := .Options}}{{if eq $k "com.docker.network.bridge.name"}}{{$v}}{{end}}{{end}}'

# Docker's default bridge first, then the project's own. Docker is asked for
# both rather than assuming docker0, since daemon.json can rename it.
load_bridges() {
  local out id name default=docker0
  local -a ids=() own=()
  BRIDGES=()
  if ! docker_enabled; then BRIDGES=("$default"); return 0; fi

  if out="$(docker_as_user network inspect --format "$BRIDGE_NAME_FORMAT" bridge 2>/dev/null)"; then
    read -r id name <<<"$out"
    [[ -n "${name:-}" ]] && default="$name"
  fi
  valid_bridge "$default" || die "Docker reported a default bridge name this cannot use: $default"
  BRIDGES=("$default")

  [[ -n "$PROJECT" ]] || return 0
  out="$(docker_as_user network ls -q --no-trunc --filter driver=bridge \
    --filter "label=com.docker.compose.project=$PROJECT")" \
    || die "could not list the Docker networks"
  [[ -n "$out" ]] || return 0
  mapfile -t ids <<<"$out"
  out="$(docker_as_user network inspect --format "$BRIDGE_NAME_FORMAT" "${ids[@]}")" \
    || die "could not inspect the Odysseus networks"
  while read -r id name; do
    [[ -n "$id" ]] || continue
    [[ -n "${name:-}" ]] || name="br-${id:0:12}"
    valid_bridge "$name" || die "Docker reported a bridge name this cannot use: $name"
    [[ "$name" == "$default" ]] || own+=("$name")
  done <<<"$out"
  (( ${#own[@]} == 0 )) || mapfile -t own < <(printf '%s\n' "${own[@]}" | sort -u)
  BRIDGES+=("${own[@]}")
}

join_names() { local IFS=,; printf '%s' "$*" | sed 's/,/, /g'; }

# ── The firewall block ──────────────────────────────────────────

# POLICY_BODY is read once, through the privileged reader: /etc/nftables is
# root-only on Fedora.
POLICY_BODY=""
require_policy() {
  POLICY_BODY="$(read_root_file "$LIVE_NFT" 2>/dev/null)" || POLICY_BODY=""
  if [[ -z "$POLICY_BODY" ]]; then
    if root_path_exists "$LIVE_NFT"; then
      die "the firewall policy at $LIVE_NFT needs privilege to read (try: sudo \"\$(command -v tkoc)\" odysseus status)"
    fi
    die "no firewall policy is installed at $LIVE_NFT (run: tkoc firewall strong)"
  fi
  grep -Fq "$BEGIN_MARKER" <<<"$POLICY_BODY" \
    || die "the installed policy predates tkoc odysseus; re-apply your firewall tier (tkoc firewall strong, say), then retry"
  if ! grep -Fq "$HOST_BEGIN" <<<"$POLICY_BODY"; then
    POLICY_BODY="$(add_host_block)" \
      || die "the installed policy has no input drop to put the model-port block above; re-apply your firewall tier, then retry"
  fi
}

# A policy installed before the model-port block existed gets it, inert, right
# above the input chain's final log-and-drop, where a fresh tier has it. Only
# in memory: it is written out when on or off next changes something.
add_host_block() {
  awk -v hb="$HOST_BEGIN" -v he="$HOST_END" -v off="$OFF_PREFIX" '
    !done && /^[[:space:]]+limit rate .* log prefix "tkoc input drop: "/ {
      print "        " hb
      print "        # Odysseus calling model servers on this machine (Ollama, llamakit)."
      print "        # Added by tkoc odysseus to a policy installed before this block"
      print "        # existed; a fresh firewall tier explains it in full."
      print "        # This whole block is rewritten by `tkoc odysseus on|off`; do not"
      print "        # hand-edit between the BEGIN/END markers."
      print off "         iifname { \"docker0\" } tcp dport { 11434 } counter accept"
      print "        " he
      print ""
      done = 1
    }
    { print }
    END { if (!done) exit 3 }
  ' <<<"$POLICY_BODY"
}

block_state() {
  awk -v b="$BEGIN_MARKER" -v e="$END_MARKER" '
    index($0, b) { inside = 1; next }
    index($0, e) { inside = 0; next }
    inside && /^[[:space:]]+iifname[[:space:]]/ { live = 1 }
    END { print (live ? "on" : "off") }
  ' <<<"$POLICY_BODY"
}

# The names in the block's rule, whether it is live or commented out.
block_bridges() {
  awk -v b="$BEGIN_MARKER" -v e="$END_MARKER" '
    index($0, b) { inside = 1; next }
    index($0, e) { inside = 0; next }
    inside && /iifname \{/ {
      s = $0
      sub(/.*iifname \{/, "", s); sub(/\}.*/, "", s); gsub(/[",]/, " ", s)
      print s; exit
    }
  ' <<<"$POLICY_BODY"
}

# The ports in the model-port rule, whether it is live or commented out.
block_ports() {
  awk -v b="$HOST_BEGIN" -v e="$HOST_END" '
    index($0, b) { inside = 1; next }
    index($0, e) { inside = 0; next }
    inside && /tcp dport \{/ {
      s = $0
      sub(/.*tcp dport \{/, "", s); sub(/\}.*/, "", s); gsub(/,/, " ", s)
      print s; exit
    }
  ' <<<"$POLICY_BODY"
}

host_block_state() {
  awk -v b="$HOST_BEGIN" -v e="$HOST_END" '
    index($0, b) { inside = 1; next }
    index($0, e) { inside = 0; next }
    inside && /^[[:space:]]+iifname[[:space:]]/ { live = 1 }
    END { print (live ? "on" : "off") }
  ' <<<"$POLICY_BODY"
}

vm_net_state() {
  awk -v b='# TKOC_VM_NET_BEGIN' -v e='# TKOC_VM_NET_END' '
    index($0, b) { inside = 1; next }
    index($0, e) { inside = 0; next }
    inside && /^[[:space:]]+iifname.*accept[[:space:]]*$/ { live = 1 }
    END { print (live ? "on" : "off") }
  ' <<<"$POLICY_BODY"
}

# Usage: render_policy on|off <bridge>...
# Both blocks get the same bridges; the input block also gets MODEL_PORTS.
# Comments inside the blocks are kept; their rules are replaced.
render_policy() {
  local want="$1" prefix="" set ports; shift
  set="$(printf '"%s", ' "$@")"; set="${set%, }"
  ports="$(join_ports "${MODEL_PORTS[@]}")"
  [[ "$want" == off ]] && prefix="$OFF_PREFIX "
  awk -v b="$BEGIN_MARKER" -v e="$END_MARKER" -v hb="$HOST_BEGIN" -v he="$HOST_END" \
      -v p="$prefix" -v s="$set" -v ports="$ports" '
    index($0, hb) { inside = 1; print; next }
    index($0, he) {
      printf "%s        iifname { %s } tcp dport { %s } counter accept\n", p, s, ports
      inside = 0; print; next
    }
    index($0, b) { inside = 1; print; next }
    index($0, e) {
      printf "%s        iifname { %s } counter name forward_odysseus accept\n", p, s
      printf "%s        oifname { %s } ct state established,related accept\n", p, s
      inside = 0; print; next
    }
    inside && (/^[[:space:]]+(iifname|oifname)[[:space:]]/ || index($0, "# TKOC_ODYSSEUS_OFF:") == 1) { next }
    { print }
  ' <<<"$POLICY_BODY"
}

# Usage: net_apply on|off <bridge>...
#
# Every step is checked explicitly rather than left to `set -e`: off runs this
# in a `( ... ) || rc=$?` subshell, where bash ignores -e, and a failed install
# must never be reported as a change.
net_apply() {
  local want="$1" body tmp how; shift
  body="$(render_policy "$want" "$@")" || die "could not render the Odysseus block"
  if [[ "$body" == "$POLICY_BODY" ]]; then
    if [[ "$want" == on ]]; then
      tkoc_same "Odysseus network" "already on: $(join_names "$@"); model ports $(join_ports "${MODEL_PORTS[@]}")"
    else
      tkoc_same "Odysseus network" "already off"
    fi
    return 0
  fi

  tkoc_state_capture_file "$LIVE_NFT" || die "could not record $LIVE_NFT for rollback"
  tkoc_state_capture_nftables "inet tkoc_host" || die "could not record the live firewall for rollback"
  tmp="$(mktemp "${TMPDIR:-/tmp}/tkoc-odysseus.XXXXXX")" || die "could not create a temporary file"
  printf '%s\n' "$body" > "$tmp" || { rm -f -- "$tmp"; die "could not write $tmp"; }
  # A failed check still dies loudly on stderr; only the success line is
  # dropped, since the change report below says the policy went in.
  tkoc_validate_nft "$tmp" privileged >/dev/null
  run_root_path "$LIVE_NFT" install -m 0600 -- "$tmp" "$LIVE_NFT" \
    || { rm -f -- "$tmp"; die "could not install $LIVE_NFT"; }
  rm -f -- "$tmp"
  POLICY_BODY="$body"

  if [[ "$want" == on ]]; then
    how="$(join_names "$@") can reach out, and this host's TCP $(join_ports "${MODEL_PORTS[@]}")"
  else
    how="Docker bridges blocked again"
  fi
  if command -v nft >/dev/null 2>&1 && [[ -z "${TKOC_TEST_ROOT:-}" ]]; then
    run_root nft --file "$LIVE_NFT" \
      || die "$LIVE_NFT was written but did not load; the previous ruleset is still live"
    how+=", firewall reloaded"
  fi
  tkoc_change "$want" "Odysseus network" "$how"
}

# ── The stack ───────────────────────────────────────────────────

# "<service> <state> <status...>" per container, created or not.
service_states() { compose ps -a --format '{{.Service}} {{.State}} {{.Status}}' 2>/dev/null || true; }

app_url() {
  local addr
  addr="$(compose port odysseus 7000 2>/dev/null)" || return 1
  [[ -n "$addr" ]] || return 1
  addr="${addr/#0.0.0.0:/127.0.0.1:}"
  addr="${addr/#\[::\]:/127.0.0.1:}"
  printf 'http://%s' "$addr"
}

report_services() {
  local want="$1" before="$2" after svc state status was
  local -A old=()
  while read -r svc state _; do [[ -n "$svc" ]] && old["$svc"]="$state"; done <<<"$before"
  after="$(service_states)"
  local changed=0
  while read -r svc state status; do
    [[ -n "$svc" ]] || continue
    was="${old[$svc]:-}"
    if [[ "$want" == on && "$state" == running && "$was" != running ]]; then
      tkoc_change on "$svc" "started"; ((changed+=1))
    elif [[ "$want" == off && "$was" == running && "$state" != running ]]; then
      tkoc_change off "$svc" "stopped"; ((changed+=1))
    elif [[ "$want" == on && "$state" != running ]]; then
      tkoc_skipped "$svc" "$state${status:+ ($status)}"
    fi
  done <<<"$after"
  (( changed > 0 )) || tkoc_same "Odysseus containers" "already $([[ "$want" == on ]] && printf running || printf stopped)"
}

# ── on / off / status ───────────────────────────────────────────

BUILD=no

verdict() {
  local want="$1" rc="$2" url="${3:-}"
  tkoc_bool_enabled TKOC_DRY_RUN disabled && return 0
  printf '\n'
  if (( rc != 0 )); then
    warn "finished with errors; everything listed above did change"
  elif [[ "$want" == on ]]; then
    if tkoc_color; then printf '\033[1;32mOdysseus is ON\033[0m'; else printf 'Odysseus is ON'; fi
    printf ': its containers can reach the network%s\n' "${url:+; open $url}"
  else
    if tkoc_color; then printf '\033[1;31mOdysseus is OFF\033[0m'; else printf 'Odysseus is OFF'; fi
    if [[ "$(vm_net_state)" == on ]]; then
      printf ': its containers are stopped, but tkoc vm net on still lets Docker out\n'
    else
      printf ': its network is closed and its containers are stopped\n'
    fi
  fi
}

# Usage: odysseus_on [net]   -- "net" stops after the firewall half.
odysseus_on() {
  local scope="${1:-all}" before url=""
  require_policy
  if docker_enabled; then
    require_docker
    require_dir
    load_project
  fi
  load_bridges
  load_model_ports

  if tkoc_bool_enabled TKOC_DRY_RUN disabled; then
    local allow="${BRIDGES[0]} and the Odysseus network once compose creates it" build=""
    (( ${#BRIDGES[@]} > 1 )) && allow="$(join_names "${BRIDGES[@]}")"
    [[ "$BUILD" == yes ]] && build=" --build"
    log "[dry-run] would let $allow reach out through the forward chain, and call this host on TCP $(join_ports "${MODEL_PORTS[@]}"), and reload the firewall"
    [[ "$scope" == net ]] \
      || log "[dry-run] would then run docker compose up -d$build in ${ODY_DIR:-the Odysseus checkout}"
    return 0
  fi

  tkoc_section "Odysseus network"
  net_apply on "${BRIDGES[@]}"
  if [[ "$scope" == net ]]; then
    (( ${#BRIDGES[@]} > 1 )) || ! docker_enabled \
      || tkoc_skipped "Odysseus compose network" "not created yet; tkoc odysseus on adds it"
    return 0
  fi

  tkoc_section "Odysseus containers"
  if ! docker_enabled; then
    tkoc_same "Odysseus containers" "untouched in a test root"
    return 0
  fi
  before="$(service_states)"
  local -a create=(up --no-start)
  [[ "$BUILD" == yes ]] && create+=(--build)
  compose "${create[@]}" \
    || die "docker compose could not create the stack; the network half is on (tkoc odysseus off closes it)"

  # Creating the stack made its network if it was missing. Allow that bridge
  # now, before any container starts.
  local had="${BRIDGES[*]}"
  load_bridges
  [[ "${BRIDGES[*]}" == "$had" ]] || net_apply on "${BRIDGES[@]}"

  compose up -d \
    || die "docker compose could not start the stack; see its output above (tkoc odysseus off closes the network)"
  report_services on "$before"
  url="$(app_url)" || url=""
  verdict on 0 "$url"
}

# Every step makes the machine safer, so off keeps going past a failure and
# reports it at the end. The network goes first.
odysseus_off() {
  local scope="${1:-all}" rc=0 before
  local -a kept=()
  require_policy
  read -r -a kept <<<"$(block_bridges)"
  (( ${#kept[@]} > 0 )) || kept=(docker0)
  read -r -a MODEL_PORTS <<<"$(block_ports)"
  (( ${#MODEL_PORTS[@]} > 0 )) || MODEL_PORTS=("${DEFAULT_MODEL_PORTS[@]}")

  if tkoc_bool_enabled TKOC_DRY_RUN disabled; then
    log "[dry-run] would block $(join_names "${kept[@]}") again, out and to this host's model ports, live connections included, and reload the firewall"
    [[ "$scope" == net ]] || log "[dry-run] would then run docker compose stop in the Odysseus checkout"
    return 0
  fi

  tkoc_section "Odysseus network"
  ( net_apply off "${kept[@]}" ) || rc=$?
  if [[ "$(vm_net_state)" == on ]]; then
    tkoc_skipped "Docker bridges" "still open: tkoc vm net is on, which lets every guest out"
  fi
  [[ "$scope" == net ]] && return "$rc"

  tkoc_section "Odysseus containers"
  if ! docker_enabled; then
    tkoc_same "Odysseus containers" "untouched in a test root"
  elif ! docker_ready; then
    tkoc_same "Odysseus containers" "Docker is not running, so neither are they"
  elif ! resolve_dir; then
    tkoc_skipped "Odysseus containers" "no checkout found; stop them with --dir PATH"
    rc=1
  else
    before="$(service_states)"
    if compose stop; then
      report_services off "$before"
    else
      tkoc_skipped "Odysseus containers" "docker compose stop failed; see above"
      rc=1
    fi
  fi
  verdict off "$rc"
  return "$rc"
}

odysseus_status() {
  local scope="${1:-all}" state bridge url
  local -a allowed=() missing=()
  require_policy
  state="$(block_state)"
  read -r -a allowed <<<"$(block_bridges)"
  if [[ "$state" == on ]]; then
    printf '  Odysseus network: on (%s)\n' "$(join_names "${allowed[@]}")"
  else
    printf '  Odysseus network: off\n'
  fi
  local -a ports=()
  read -r -a ports <<<"$(block_ports)"
  if [[ "$(host_block_state)" == on ]]; then
    printf '  model servers on this host: reachable on TCP %s\n' "$(join_ports "${ports[@]}")"
  else
    printf '  model servers on this host: not reachable\n'
  fi
  if [[ "$(vm_net_state)" == on ]]; then
    printf '  note: tkoc vm net is on, so every Docker bridge has network either way\n'
  fi

  if [[ "$scope" != net ]] && docker_enabled; then
    if ! docker_ready; then
      printf '  Docker: not running or not reachable\n'
    elif ! resolve_dir; then
      printf '  checkout: not found (pass --dir PATH or set TKOC_ODYSSEUS_DIR)\n'
    else
      load_project
      load_bridges
      printf '  checkout: %s (compose project %s)\n' "$ODY_DIR" "$PROJECT"
      if [[ "$state" == on ]]; then
        for bridge in "${BRIDGES[@]}"; do
          [[ " ${allowed[*]} " == *" $bridge "* ]] || missing+=("$bridge")
        done
        (( ${#missing[@]} == 0 )) \
          || printf '  WARNING: %s not allowed, so Odysseus cannot reach the network; run tkoc odysseus on\n' \
               "$(join_names "${missing[@]}")"
      fi
      local svc cstate status lines
      lines="$(service_states)"
      if [[ -z "$lines" ]]; then
        printf '  containers: none created yet\n'
      else
        printf '  containers:\n'
        while read -r svc cstate status; do
          [[ -n "$svc" ]] && printf '    %-10s %s\n' "$svc" "${status:-$cstate}"
        done <<<"$lines"
      fi
      if url="$(app_url)"; then printf '  open: %s\n' "$url"; fi
    fi
  fi
  printf '  policy: %s\n' "$LIVE_NFT"
}

main() {
  local sub="${1:-status}" scope=all
  (( $# > 0 )) && shift
  if [[ "$sub" == net ]]; then
    scope=net
    sub="${1:-status}"
    (( $# > 0 )) && shift
  fi

  while (( $# > 0 )); do
    case "$1" in
      --dir)
        (( $# >= 2 )) || die "--dir needs a path"
        ODY_DIR_FLAG="$2"; shift 2 ;;
      --dir=*) ODY_DIR_FLAG="${1#--dir=}"; shift ;;
      --build) BUILD=yes; shift ;;
      --models)
        (( $# >= 2 )) || die "--models needs ports, e.g. 8081,11434"
        MODELS_FLAG="$2"; shift 2 ;;
      --models=*) MODELS_FLAG="${1#--models=}"; shift ;;
      *)
        tkoc_parse_safety_flag "$1" || die "odysseus: unknown option: $1"
        shift ;;
    esac
  done
  if [[ "$BUILD" == yes && ( "$sub" != on || "$scope" == net ) ]]; then
    die "--build only goes with tkoc odysseus on"
  fi
  if [[ -n "$MODELS_FLAG" && "$sub" != on && "$sub" != enable ]]; then
    die "--models only goes with tkoc odysseus on"
  fi

  case "$sub" in
    on|enable)   odysseus_on "$scope" ;;
    off|disable) odysseus_off "$scope" ;;
    status|show) odysseus_status "$scope" ;;
    help|--help|-h) usage ;;
    *) die "Usage: tkoc odysseus [on|off|status] | tkoc odysseus net [on|off|status]" ;;
  esac
}

main "$@"
