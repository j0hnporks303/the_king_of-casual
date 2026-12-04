#!/usr/bin/env bash
# tools/lab.sh -- a malware lab in VirtualBox: lab VMs behind a REMnux gateway.
#
#   lab VMs ── internal network "tkoc-lab" ── gateway (REMnux) ── NAT uplink ── host
#
# Lab VMs have one adapter, on a VirtualBox internal network: frames between
# VMs that never reach the host's network stack. Their only way out is the
# gateway, which answers everything itself with INetSim (fake internet) while
# its uplink's virtual cable is out, and routes to the real internet only
# while it is in. `tkoc lab uplink on|off` moves that cable, from this host, so
# the lab cannot plug itself in. The uplink is a NAT adapter bound like every
# other (see tools/vm-net.sh), so even a compromised gateway reaches no LAN
# address and nothing on this machine.
#
# Nothing here needs privilege: VirtualBox settings belong to the VMs' owner.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
# shellcheck source=../stages/lib/common.sh
source "$REPO_ROOT/stages/lib/common.sh"
# shellcheck source=../stages/lib/vbox.sh
source "$REPO_ROOT/stages/lib/vbox.sh"

LAB_NETWORK=tkoc-lab
LAB_IP=10.66.0.1
LAB_PREFIX=24
DHCP_FIRST=10.66.0.100
DHCP_LAST=10.66.0.199
CLEAN_SNAPSHOT=tkoc-lab-clean
SAVED_NICS_KEY=tkoc/lab/saved-nics
GATEWAY_SCRIPT="$REPO_ROOT/config/lab/lab-gateway.sh"
LAB_STATE_DIR="${TKOC_STATE_HOME:-${XDG_STATE_HOME:-$HOME/.local/state}/tkoc}/lab"
DEFAULT_GATEWAY_NAME=remnux-gateway

usage() {
  cat <<'HELP'
lab -- a malware lab: VMs that see fake internet, or real internet only on demand

Usage:
  tkoc lab gateway <remnux.ova|vm> [--name N]  Make the gateway (imports an OVA)
  tkoc lab add <vm>          Move a VM into the lab and take its clean snapshot
  tkoc lab uplink on|off     Real internet for the lab, or back to fake (asks first)
  tkoc lab revert <vm>       Power off and return to the clean snapshot (asks first)
  tkoc lab snapshot <vm>     Replace the clean snapshot with the VM as it is now
  tkoc lab remove <vm>       Put a VM's previous adapters back (leaves it locked down)
  tkoc lab status            Gateway, uplink, members and anything out of place

Options: --dry-run (show, change nothing), --yes (do not ask).

Lab VMs get one adapter, on the VirtualBox internal network "tkoc-lab", and
nothing else: clipboard, drag-and-drop, shared folders, remote display and
microphone are turned off. Their only way out is the gateway, a REMnux VM:

  uplink off (default)  fake internet: INetSim answers every name and every
                        connection, to any address and port, so samples run
                        and you see what they try. Nothing leaves.
  uplink on             real internet through the gateway, from your VPN's
                        exit address. Private ranges are refused, at the
                        gateway and again by this machine's firewall.

`tkoc vm on` never plugs the uplink back in. Every adapter change needs the VM
powered off. Run `tkoc vm on` before `tkoc lab gateway`, so the address the
uplink is bound to exists.
HELP
}

# ── VirtualBox access ───────────────────────────────────────────

require_vbox() {
  if [[ -n "${TKOC_TEST_ROOT:-}" && "${TKOC_TEST_VBOX:-}" != enabled ]]; then
    die "test root: VirtualBox is not touched (set TKOC_TEST_VBOX=enabled with a fake VBoxManage)"
  fi
  command -v VBoxManage >/dev/null 2>&1 || die "VirtualBox (VBoxManage) is not installed"
}

dry_run() { tkoc_bool_enabled TKOC_DRY_RUN disabled; }

# A change to a VM: shown, not made, under --dry-run.
vbox_change() {
  if dry_run; then
    printf '  [dry-run] VBoxManage %s\n' "$*"
    return 0
  fi
  vbox_manage "$@" >/dev/null
}

# Sets VM_UUID, VM_INFO, VM_NAME, VM_STATE, VM_CFG for a VM name or UUID.
load_vm() {
  VM_INFO="$(vbox_manage showvminfo "$1" --machinereadable 2>/dev/null)" \
    || die "no VirtualBox VM named $1 (VBoxManage list vms shows them)"
  VM_UUID="$(vbox_field "$VM_INFO" UUID)"
  VM_NAME="$(vbox_field "$VM_INFO" name)"
  VM_STATE="$(vbox_field "$VM_INFO" VMState)"
  VM_CFG="$(vbox_field "$VM_INFO" CfgFile)"
  [[ -n "$VM_UUID" ]] || VM_UUID="$1"
}

require_off() {
  case "$VM_STATE" in
    poweroff|aborted) ;;
    *) die "$VM_NAME is $VM_STATE; power it off first (its adapters cannot change while it runs)" ;;
  esac
}

vm_running() { [[ "$VM_STATE" == running || "$VM_STATE" == paused || "$VM_STATE" == stuck ]]; }

# The gateway, found by the role tkoc gave it. Prints its UUID, or nothing.
find_gateway() {
  local uuid
  while IFS= read -r uuid; do
    [[ -n "$uuid" ]] || continue
    [[ "$(tkoc_lab_role "$uuid")" == gateway ]] && { printf '%s\n' "$uuid"; return 0; }
  done < <(vbox_vms)
  return 0
}

# The address the policy binds NAT guests to, from the template this checkout
# installs. The installed copy is root-only, and nothing here needs root.
template_vm_source4() {
  awk '$1 == "define" && $2 == "VM_SOURCE4" && $3 == "=" { print $4; exit }' \
    "$REPO_ROOT/config/firewall/tkoc.nft"
}

# ── Adapters ────────────────────────────────────────────────────

# Recorded once, before tkoc first changes a VM's adapters, so `remove` can put
# them back: "slot=type[:attachment],cable;..." in the VM's own extra data.
save_nics() {
  [[ -n "$(vbox_extra "$VM_UUID" "$SAVED_NICS_KEY")" ]] && return 0
  local slot nic attach saved=""
  for slot in $(vbox_nic_slots "$VM_INFO"); do
    nic="$(vbox_field "$VM_INFO" "nic$slot")"
    [[ -n "$nic" && "$nic" != none ]] || continue
    case "$nic" in
      bridged)  attach="$(vbox_field "$VM_INFO" "bridgeadapter$slot")" ;;
      intnet)   attach="$(vbox_field "$VM_INFO" "intnet$slot")" ;;
      hostonly) attach="$(vbox_field "$VM_INFO" "hostonlyadapter$slot")" ;;
      *)        attach="" ;;
    esac
    [[ "$attach" != *[\;,:]* ]] || die "$VM_NAME nic $slot is attached to '$attach', which tkoc cannot record"
    saved+="$slot=$nic${attach:+:$attach},$(vbox_field "$VM_INFO" "cableconnected$slot");"
  done
  vbox_change setextradata "$VM_UUID" "$SAVED_NICS_KEY" "${saved:-none}"
}

# Every adapter but the given ones goes.
clear_other_nics() {
  local slot nic keep=" $* "
  for slot in $(vbox_nic_slots "$VM_INFO"); do
    [[ "$keep" == *" $slot "* ]] && continue
    nic="$(vbox_field "$VM_INFO" "nic$slot")"
    [[ -n "$nic" && "$nic" != none ]] || continue
    vbox_change modifyvm "$VM_UUID" "--nic$slot=none"
    tkoc_change off "$VM_NAME nic $slot" "$nic adapter removed"
  done
}

lab_adapter() { # <slot>
  vbox_change modifyvm "$VM_UUID" "--nic$1=intnet" "--intnet$1=$LAB_NETWORK" "--cable-connected$1=on"
  tkoc_change on "$VM_NAME nic $1" "on the lab network ($LAB_NETWORK)"
}

# Everything that carries data between a VM and this machine, other than the
# network: off. Shared folders are removed, not just unmounted.
lock_down() {
  local key name
  vbox_change modifyvm "$VM_UUID" --clipboard-mode=disabled --clipboard-file-transfers=disabled \
    --drag-and-drop=disabled --vrde=off --audio-in=off
  tkoc_change off "$VM_NAME host channels" "clipboard, drag-and-drop, remote display, microphone"
  while IFS= read -r key; do
    name="$(vbox_field "$VM_INFO" "$key")"
    [[ -n "$name" ]] || continue
    vbox_change sharedfolder remove "$VM_UUID" "--name=$name"
    tkoc_change off "$VM_NAME shared folder" "$name removed"
  done < <(awk -F= '$1 ~ /^SharedFolderNameMachineMapping[0-9]+$/ { print $1 }' <<<"$VM_INFO")
  if grep -q '^USBFilterActive[0-9]*="on"' <<<"$VM_INFO"; then
    tkoc_skipped "$VM_NAME USB filters" "active: matching host USB devices attach to this VM; remove them in its USB settings"
  fi
}

has_clean_snapshot() {
  vbox_manage snapshot "$VM_UUID" list --machinereadable 2>/dev/null \
    | grep -Eq "^SnapshotName(-[0-9-]+)?=\"$CLEAN_SNAPSHOT\"$"
}

take_clean_snapshot() {
  vbox_change snapshot "$VM_UUID" take "$CLEAN_SNAPSHOT" \
    "--description=tkoc lab: the state tkoc lab revert returns to"
  tkoc_change on "$VM_NAME snapshot" "$CLEAN_SNAPSHOT taken"
}

set_cable() { # <slot> on|off, live or saved
  if vm_running; then
    vbox_change controlvm "$VM_UUID" "setlinkstate$1" "$2"
  else
    vbox_change modifyvm "$VM_UUID" "--cable-connected$1=$2"
  fi
}

mac_of() { # <slot> -> aa:bb:cc:dd:ee:ff
  vbox_field "$VM_INFO" "macaddress$1" | tr '[:upper:]' '[:lower:]' | sed -E 's/(..)(..)(..)(..)(..)(..)/\1:\2:\3:\4:\5:\6/'
}

# VirtualBox NAT puts its DNS relay at .3 of the adapter's network.
uplink_dns() {
  local net
  net="$(vbox_field "$VM_INFO" "natnet$TKOC_LAB_UPLINK_SLOT")"
  if [[ -z "$net" || "$net" == nat ]]; then
    printf '10.0.2.3'
  elif [[ "$net" =~ ^([0-9]+\.[0-9]+\.[0-9]+)\.0/24$ ]]; then
    printf '%s.3' "${BASH_REMATCH[1]}"
  else
    die "$VM_NAME's NAT network $net is not a /24; set it back with: VBoxManage modifyvm $VM_NAME --nat-net1=default"
  fi
}

# ── The gateway's setup disc ────────────────────────────────────

build_gateway_iso() {
  local dir iso maker lab_mac up_mac dns
  maker="$(command -v genisoimage || command -v mkisofs || true)"
  [[ -n "$maker" ]] || die "genisoimage is needed to build the gateway's setup disc (sudo dnf install genisoimage)"
  iso="$LAB_STATE_DIR/tkoc-lab-gateway.iso"
  if dry_run; then
    printf '  [dry-run] build %s\n' "$iso" >&2
    printf '%s' "$iso"
    return 0
  fi
  lab_mac="$(mac_of 2)"; up_mac="$(mac_of 1)"; dns="$(uplink_dns)"
  [[ -n "$lab_mac" && -n "$up_mac" ]] || die "$VM_NAME's adapters have no MAC addresses to give the gateway"
  mkdir -p -- "$LAB_STATE_DIR"
  dir="$(mktemp -d "${TMPDIR:-/tmp}/tkoc-lab-iso.XXXXXX")"
  install -m 0755 -- "$GATEWAY_SCRIPT" "$dir/lab-gateway.sh"
  {
    printf '# tkoc lab gateway settings, written by tkoc lab gateway for %s\n' "$VM_NAME"
    printf 'LAB_MAC=%s\nUPLINK_MAC=%s\n' "$lab_mac" "$up_mac"
    printf 'LAB_IP=%s\nLAB_PREFIX=%s\nDHCP_FIRST=%s\nDHCP_LAST=%s\n' "$LAB_IP" "$LAB_PREFIX" "$DHCP_FIRST" "$DHCP_LAST"
    printf 'UPLINK_DNS=%s\n' "$dns"
  } > "$dir/lab.env"
  "$maker" -quiet -r -J -V TKOC_LAB -o "$iso" "$dir" || { rm -rf -- "$dir"; die "could not build $iso"; }
  rm -rf -- "$dir"
  printf '%s' "$iso"
}

# An optical drive to put the disc in: an existing one, else a free IDE slot,
# else the next free SATA port. Prints "controller|port|device", or nothing.
dvd_slot() {
  local line ctl port dev value i name type count max
  local -A ctl_type=()
  for i in $(awk -F= '$1 ~ /^storagecontrollername[0-9]+$/ { sub(/^storagecontrollername/, "", $1); print $1 }' <<<"$VM_INFO"); do
    name="$(vbox_field "$VM_INFO" "storagecontrollername$i")"
    ctl_type[$name]="$(vbox_field "$VM_INFO" "storagecontrollertype$i")"
  done
  while IFS= read -r line; do
    [[ "$line" =~ ^\"(.+)-([0-9]+)-([0-9]+)\"=\"(.*)\"$ ]] || continue
    ctl="${BASH_REMATCH[1]}" port="${BASH_REMATCH[2]}" dev="${BASH_REMATCH[3]}" value="${BASH_REMATCH[4]}"
    [[ "${ctl_type[$ctl]:-}" == I82078 ]] && continue
    if [[ "$value" == emptydrive || "${value,,}" == *.iso ]]; then
      printf '%s|%s|%s' "$ctl" "$port" "$dev"; return 0
    fi
  done <<<"$VM_INFO"
  while IFS= read -r line; do
    [[ "$line" =~ ^\"(.+)-([0-9]+)-([0-9]+)\"=\"none\"$ ]] || continue
    ctl="${BASH_REMATCH[1]}"
    [[ "${ctl_type[$ctl]:-}" == PIIX* || "${ctl_type[$ctl]:-}" == ICH6 ]] || continue
    printf '%s|%s|%s' "$ctl" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}"; return 0
  done <<<"$VM_INFO"
  for i in $(awk -F= '$1 ~ /^storagecontrollername[0-9]+$/ { sub(/^storagecontrollername/, "", $1); print $1 }' <<<"$VM_INFO"); do
    name="$(vbox_field "$VM_INFO" "storagecontrollername$i")"
    type="$(vbox_field "$VM_INFO" "storagecontrollertype$i")"
    [[ "$type" == IntelAhci ]] || continue
    count="$(vbox_field "$VM_INFO" "storagecontrollerportcount$i")"
    max=-1
    while IFS= read -r line; do
      [[ "$line" =~ ^\"(.+)-([0-9]+)-0\"=\"(.*)\"$ ]] || continue
      [[ "${BASH_REMATCH[1]}" == "$name" && "${BASH_REMATCH[3]}" != none ]] || continue
      (( BASH_REMATCH[2] > max )) && max="${BASH_REMATCH[2]}"
    done <<<"$VM_INFO"
    max=$(( max + 1 ))
    (( max < ${count:-30} )) || continue
    printf '%s|%s|0' "$name" "$max"; return 0
  done
  return 0
}

attach_iso() {
  local iso="$1" slot ctl port dev
  slot="$(dvd_slot)"
  if [[ -z "$slot" ]]; then
    tkoc_skipped "$VM_NAME setup disc" "no drive to put it in; attach $iso in the VM's Storage settings"
    return 0
  fi
  IFS='|' read -r ctl port dev <<<"$slot"
  vbox_change storageattach "$VM_UUID" "--storagectl=$ctl" "--port=$port" "--device=$dev" \
    --type=dvddrive "--medium=$iso"
  tkoc_change on "$VM_NAME setup disc" "in its $ctl drive ($iso)"
}

# ── Commands ────────────────────────────────────────────────────

cmd_gateway() {
  local target="" name="$DEFAULT_GATEWAY_NAME" existing iso source4
  while (( $# > 0 )); do
    case "$1" in
      --name) [[ -n "${2:-}" ]] || die "--name needs a VM name"; name="$2"; shift 2; continue ;;
      --name=*) name="${1#--name=}" ;;
      -*) tkoc_parse_safety_flag "$1" || die "lab gateway: unknown option: $1" ;;
      *) [[ -z "$target" ]] || die "lab gateway: one VM or OVA at a time"; target="$1" ;;
    esac
    shift
  done
  [[ -n "$target" ]] || die "Usage: tkoc lab gateway <remnux.ova|vm> [--name N]"
  [[ "$name" =~ ^[A-Za-z0-9._-]+$ ]] || die "VM names here are letters, digits, . _ and -"
  source4="$(template_vm_source4)"
  tkoc_valid_ipv4 "${source4:-}" || die "config/firewall/tkoc.nft has no VM_SOURCE4"

  tkoc_section "Lab gateway"
  if [[ "$target" == *.ova || "$target" == *.ovf ]]; then
    [[ -r "$target" ]] || die "cannot read $target"
    vbox_manage showvminfo "$name" >/dev/null 2>&1 \
      && die "a VM named $name already exists; pick another with --name, or give tkoc lab gateway $name"
    if dry_run; then
      printf '  [dry-run] VBoxManage import %s --vsys=0 --vmname=%s\n' "$target" "$name"
      return 0
    fi
    log "importing $target as $name (this takes a few minutes)"
    vbox_manage import "$target" --vsys=0 "--vmname=$name" >/dev/null || die "import of $target failed"
    tkoc_change on "$name" "imported from $(basename -- "$target")"
    target="$name"
  fi

  load_vm "$target"
  require_off
  existing="$(find_gateway)"
  [[ -z "$existing" || "$existing" == "$VM_UUID" ]] \
    || die "the lab already has a gateway ($existing); tkoc lab remove it first"
  [[ "$(tkoc_lab_role "$VM_UUID")" != member ]] \
    || die "$VM_NAME is a lab member; a VM that may hold malware cannot be the gateway"

  save_nics
  vbox_change modifyvm "$VM_UUID" "--nic1=nat" "--cable-connected1=off" \
    "--nat-bind-ip1=$source4" "--nat-dns-host-resolver1=on" "--nat-localhostreachable1=off"
  tkoc_change off "$VM_NAME nic 1" "uplink: NAT bound to $source4, cable out (fake internet)"
  vbox_change modifyvm "$VM_UUID" "--nic2=intnet" "--intnet2=$LAB_NETWORK" "--cable-connected2=on" \
    "--nic-promisc2=allow-vms"
  tkoc_change on "$VM_NAME nic 2" "the lab network ($LAB_NETWORK), sees all lab traffic"
  clear_other_nics 1 2
  lock_down
  vbox_change setextradata "$VM_UUID" "$TKOC_LAB_ROLE_KEY" gateway

  dry_run || load_vm "$VM_UUID"
  iso="$(build_gateway_iso)"
  attach_iso "$iso"

  cat <<EOF

Next, inside $VM_NAME (REMnux's login is remnux / malware unless you changed it):
  1. Plug the uplink in, so it can install what it is missing:   tkoc lab uplink on
  2. In a terminal there:
       sudo mount -o ro /dev/sr0 /mnt && sudo bash /mnt/lab-gateway.sh install
  3. Unplug it again:                                            tkoc lab uplink off
Then: tkoc lab add <vm> for each VM to put behind it, and tkoc lab status.
EOF
}

cmd_add() {
  local target=""
  while (( $# > 0 )); do
    case "$1" in
      -*) tkoc_parse_safety_flag "$1" || die "lab add: unknown option: $1" ;;
      *) [[ -z "$target" ]] || die "lab add: one VM at a time"; target="$1" ;;
    esac
    shift
  done
  [[ -n "$target" ]] || die "Usage: tkoc lab add <vm>"
  load_vm "$target"
  [[ "$(tkoc_lab_role "$VM_UUID")" != gateway ]] || die "$VM_NAME is the lab gateway"
  require_off
  tkoc_section "Lab: $VM_NAME"
  [[ -n "$(find_gateway)" ]] \
    || tkoc_skipped "lab gateway" "none yet, so lab VMs get no address until tkoc lab gateway"
  save_nics
  lab_adapter 1
  clear_other_nics 1
  lock_down
  vbox_change setextradata "$VM_UUID" "$TKOC_LAB_ROLE_KEY" member
  if has_clean_snapshot; then
    tkoc_same "$VM_NAME snapshot" "$CLEAN_SNAPSHOT already exists (tkoc lab snapshot replaces it)"
  else
    take_clean_snapshot
  fi
}

cmd_remove() {
  local target="" saved entry slot kind attach cable source4
  local -a entries=() rest=()
  while (( $# > 0 )); do
    case "$1" in
      -*) tkoc_parse_safety_flag "$1" || die "lab remove: unknown option: $1" ;;
      *) [[ -z "$target" ]] || die "lab remove: one VM at a time"; target="$1" ;;
    esac
    shift
  done
  [[ -n "$target" ]] || die "Usage: tkoc lab remove <vm>"
  load_vm "$target"
  [[ -n "$(tkoc_lab_role "$VM_UUID")" ]] || die "$VM_NAME is not in the lab"
  require_off
  saved="$(vbox_extra "$VM_UUID" "$SAVED_NICS_KEY")"
  source4="$(template_vm_source4)"
  tkoc_section "Lab: removing $VM_NAME"
  if [[ "$(tkoc_lab_role "$VM_UUID")" == member ]]; then
    warn "$VM_NAME may have run malware. Its old adapters give it the internet, or more, again."
    tkoc_confirm "Put $VM_NAME's previous adapters back?" || die "left in the lab"
  fi
  clear_other_nics
  IFS=';' read -r -a entries <<<"${saved/#none/}"
  for entry in "${entries[@]}"; do
    [[ "$entry" =~ ^([0-9]+)=([a-z]+)(:([^,]*))?,(on|off)$ ]] || { warn "skipping unreadable saved adapter: $entry"; continue; }
    slot="${BASH_REMATCH[1]}" kind="${BASH_REMATCH[2]}" attach="${BASH_REMATCH[4]}" cable="${BASH_REMATCH[5]}"
    rest=()
    case "$kind" in
      nat)      rest=("--nat-bind-ip$slot=$source4" "--nat-dns-host-resolver$slot=on" "--nat-localhostreachable$slot=off") ;;
      bridged)  rest=("--bridge-adapter$slot=$attach")
                warn "$VM_NAME nic $slot is bridged again: on your LAN, below this machine's firewall" ;;
      intnet)   rest=("--intnet$slot=$attach") ;;
      hostonly) rest=("--host-only-adapter$slot=$attach") ;;
      null)     ;;
      *)        warn "$VM_NAME nic $slot was $kind${attach:+ ($attach)}; tkoc cannot restore that type, set it in the VM's settings"
                continue ;;
    esac
    vbox_change modifyvm "$VM_UUID" "--nic$slot=$kind" "--cable-connected$slot=$cable" "${rest[@]}"
    tkoc_change on "$VM_NAME nic $slot" "$kind${attach:+ ($attach)} restored, cable $cable"
  done
  vbox_change setextradata "$VM_UUID" "$TKOC_LAB_ROLE_KEY"
  vbox_change setextradata "$VM_UUID" "$SAVED_NICS_KEY"
  tkoc_same "$VM_NAME host channels" "left off; turn them on in its settings if you want them"
}

cmd_uplink() {
  local want="${1:-status}" gw source4 bound
  (( $# > 0 )) && shift
  while (( $# > 0 )); do
    tkoc_parse_safety_flag "$1" || die "lab uplink: unknown option: $1"
    shift
  done
  gw="$(find_gateway)"
  [[ -n "$gw" ]] || die "the lab has no gateway yet (tkoc lab gateway <remnux.ova|vm>)"
  load_vm "$gw"
  case "$want" in
    status|show)
      if [[ "$(vbox_field "$VM_INFO" "cableconnected$TKOC_LAB_UPLINK_SLOT")" == on ]]; then
        printf 'lab uplink: PLUGGED IN -- lab VMs have REAL internet\n'
      else
        printf 'lab uplink: unplugged -- lab VMs see fake internet (INetSim)\n'
      fi
      return 0 ;;
    off|disable)
      tkoc_section "Lab uplink"
      set_cable "$TKOC_LAB_UPLINK_SLOT" off
      tkoc_change off "$VM_NAME uplink" "unplugged: the lab sees fake internet"
      return 0 ;;
    on|enable) ;;
    *) die "Usage: tkoc lab uplink on|off|status" ;;
  esac

  # Real internet only through the bound uplink, never an open one.
  source4="$(template_vm_source4)"
  [[ "$(vbox_field "$VM_INFO" "nic$TKOC_LAB_UPLINK_SLOT")" == nat ]] \
    || die "$VM_NAME's uplink is not a NAT adapter; run tkoc lab gateway $VM_NAME again"
  bound="$(vbox_nat_bind_ip "$VM_CFG" "$TKOC_LAB_UPLINK_SLOT")"
  [[ -n "$source4" && "$bound" == "$source4" ]] \
    || die "$VM_NAME's uplink is not bound to $source4, so it could reach your LAN; power it off and run tkoc lab gateway $VM_NAME again"
  if [[ -z "${TKOC_TEST_ROOT:-}" ]]; then
    # shellcheck disable=SC2034  # read by vm_source_present
    VM_SOURCE4="$source4"
    vm_source_present || die "$VM_IFACE does not carry $source4, so the uplink has no way out; run tkoc vm on first"
  fi
  printf 'Lab VMs get REAL internet: anything running in them can reach its servers,\n'
  printf 'from your VPN'"'"'s exit address, until: tkoc lab uplink off\n'
  tkoc_confirm "Plug the lab uplink in?" || die "left unplugged"
  tkoc_section "Lab uplink"
  set_cable "$TKOC_LAB_UPLINK_SLOT" on
  tkoc_change on "$VM_NAME uplink" "PLUGGED IN: the lab has real internet (tkoc lab uplink off)"
}

cmd_revert() {
  local target="" i
  while (( $# > 0 )); do
    case "$1" in
      -*) tkoc_parse_safety_flag "$1" || die "lab revert: unknown option: $1" ;;
      *) [[ -z "$target" ]] || die "lab revert: one VM at a time"; target="$1" ;;
    esac
    shift
  done
  [[ -n "$target" ]] || die "Usage: tkoc lab revert <vm>"
  load_vm "$target"
  has_clean_snapshot || die "$VM_NAME has no $CLEAN_SNAPSHOT snapshot (tkoc lab add $VM_NAME takes it)"
  tkoc_confirm "Power $VM_NAME off and discard everything since $CLEAN_SNAPSHOT?" || die "nothing changed"
  tkoc_section "Lab: reverting $VM_NAME"
  if vm_running; then
    vbox_change controlvm "$VM_UUID" poweroff
    tkoc_change off "$VM_NAME" "powered off"
    if ! dry_run; then
      for i in {1..30}; do
        load_vm "$VM_UUID"
        vm_running || break
        (( i < 30 )) || die "$VM_NAME did not power off"
        sleep 1
      done
    fi
  fi
  vbox_change snapshot "$VM_UUID" restore "$CLEAN_SNAPSHOT"
  tkoc_change on "$VM_NAME" "back at $CLEAN_SNAPSHOT"
}

cmd_snapshot() {
  local target=""
  while (( $# > 0 )); do
    case "$1" in
      -*) tkoc_parse_safety_flag "$1" || die "lab snapshot: unknown option: $1" ;;
      *) [[ -z "$target" ]] || die "lab snapshot: one VM at a time"; target="$1" ;;
    esac
    shift
  done
  [[ -n "$target" ]] || die "Usage: tkoc lab snapshot <vm>"
  load_vm "$target"
  [[ "$(tkoc_lab_role "$VM_UUID")" == member ]] || die "$VM_NAME is not a lab member (tkoc lab add $VM_NAME)"
  require_off
  tkoc_section "Lab: $VM_NAME"
  if has_clean_snapshot; then
    tkoc_confirm "Replace $VM_NAME's clean snapshot with the VM as it is now? Only do this if nothing has run in it since." \
      || die "nothing changed"
    vbox_change snapshot "$VM_UUID" delete "$CLEAN_SNAPSHOT"
    tkoc_change off "$VM_NAME snapshot" "old $CLEAN_SNAPSHOT deleted"
  fi
  take_clean_snapshot
}

cmd_status() {
  local uuid info name state role slot nic net members=0 strays="" gw="" cable source4 bound
  source4="$(template_vm_source4)"
  printf 'Lab network: %s (%s/%s)\n' "$LAB_NETWORK" "${LAB_IP%.*}.0" "$LAB_PREFIX"
  while IFS= read -r uuid; do
    [[ -n "$uuid" ]] || continue
    info="$(vbox_manage showvminfo "$uuid" --machinereadable 2>/dev/null)" || continue
    name="$(vbox_field "$info" name)"
    state="$(vbox_field "$info" VMState)"
    role="$(tkoc_lab_role "$uuid")"
    case "$role" in
      gateway)
        gw="$name"
        cable="$(vbox_field "$info" "cableconnected$TKOC_LAB_UPLINK_SLOT")"
        bound="$(vbox_nat_bind_ip "$(vbox_field "$info" CfgFile)" "$TKOC_LAB_UPLINK_SLOT")"
        printf '  gateway:  %s (%s)\n' "$name" "$state"
        if [[ "$cable" == on ]]; then
          printf '  uplink:   PLUGGED IN -- REAL internet (tkoc lab uplink off)\n'
        else
          printf '  uplink:   unplugged -- fake internet\n'
        fi
        if [[ "$(vbox_field "$info" "nic$TKOC_LAB_UPLINK_SLOT")" != nat || "$bound" != "$source4" ]]; then
          printf '  WARNING: the uplink is not a NAT adapter bound to %s; run tkoc lab gateway %s\n' "$source4" "$name"
        fi
        ;;
      member)
        ((members+=1))
        printf '  member:   %-20s %-10s clean snapshot: %s\n' "$name" "$state" \
          "$(VM_UUID="$uuid" has_clean_snapshot && printf yes || printf 'NO (tkoc lab snapshot %s)' "$name")"
        for slot in $(vbox_nic_slots "$info"); do
          nic="$(vbox_field "$info" "nic$slot")"
          net="$(vbox_field "$info" "intnet$slot")"
          [[ -z "$nic" || "$nic" == none ]] && continue
          [[ "$nic" == intnet && "$net" == "$LAB_NETWORK" ]] && continue
          printf '  WARNING: %s nic %s is %s, a way out of the lab\n' "$name" "$slot" "$nic"
        done
        [[ "$(vbox_field "$info" clipboard)" == disabled && "$(vbox_field "$info" draganddrop)" == disabled ]] \
          || printf '  WARNING: %s has clipboard or drag-and-drop on\n' "$name"
        ;;
      *)
        for slot in $(vbox_nic_slots "$info"); do
          [[ "$(vbox_field "$info" "nic$slot")" == intnet && "$(vbox_field "$info" "intnet$slot")" == "$LAB_NETWORK" ]] \
            && strays+=" $name"
        done
        ;;
    esac
  done < <(vbox_vms)
  [[ -n "$gw" ]] || printf '  gateway:  none (tkoc lab gateway <remnux.ova|vm>)\n'
  (( members > 0 )) || printf '  members:  none (tkoc lab add <vm>)\n'
  [[ -z "$strays" ]] || printf '  WARNING: on the lab network without tkoc lab add:%s\n' "$strays"
  return 0
}

main() {
  local sub="${1:-status}"
  (( $# > 0 )) && shift
  case "$sub" in
    help|--help|-h) usage; return 0 ;;
  esac
  require_vbox
  case "$sub" in
    gateway)  cmd_gateway "$@" ;;
    add)      cmd_add "$@" ;;
    remove)   cmd_remove "$@" ;;
    uplink)   cmd_uplink "$@" ;;
    revert)   cmd_revert "$@" ;;
    snapshot) cmd_snapshot "$@" ;;
    status|show) cmd_status ;;
    *) die "Usage: tkoc lab gateway|add|remove|uplink|revert|snapshot|status (tkoc lab help)" ;;
  esac
}

main "$@"
