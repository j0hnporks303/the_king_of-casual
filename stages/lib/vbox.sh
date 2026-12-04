#!/usr/bin/env bash
# stages/lib/vbox.sh -- VirtualBox helpers shared by tkoc vm net and tkoc lab.
#
# Sourced after common.sh. Nothing here needs privilege: VirtualBox settings
# belong to the user who owns the VMs.

# VBoxManage must run as the VMs' owner, even when the firewall part of a
# command is run through sudo: registrations are per-user.
vbox_manage() {
  if (( EUID == 0 )) && [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != root ]]; then
    sudo -u "$SUDO_USER" -H VBoxManage "$@"
  else
    VBoxManage "$@"
  fi
}

vbox_vms() {
  local listing line
  listing="$(vbox_manage list vms)" || die "could not list VirtualBox VMs"
  while IFS= read -r line; do
    [[ "$line" =~ \{([[:xdigit:]-]{36})\}$ ]] && printf '%s\n' "${BASH_REMATCH[1]}"
  done <<<"$listing"
}

# One value from `showvminfo --machinereadable` output, quotes removed.
vbox_field() {
  local info="$1" key="$2"
  awk -F= -v key="$key" '$1 == key { sub(/^[^=]*=/, ""); gsub(/^"|"$/, ""); print; exit }' <<<"$info"
}

# The adapter slots a VM has, configured or not (ICH9 machines have up to 36).
vbox_nic_slots() {
  awk -F= '$1 ~ /^nic[0-9]+$/ { sub(/^nic/, "", $1); print $1 }' <<<"$1" | sort -n
}

# The NAT bind address of adapter <slot> (1-based), read from the VM's settings
# file: VBoxManage does not print it. Empty when unset or unreadable. The file
# is VirtualBox's own and owned by this user.
vbox_nat_bind_ip() {
  local config="$1" slot="$2"
  [[ -r "$config" ]] || return 0
  python3 -I - "$config" "$((slot - 1))" 2>/dev/null <<'PY' || true
import sys
import xml.etree.ElementTree as ET
path, slot = sys.argv[1], sys.argv[2]
network = ET.parse(path).getroot().find("./{*}Machine/{*}Hardware/{*}Network")
for adapter in network if network is not None else []:
    if adapter.get("slot") == slot:
        nat = adapter.find("{*}NAT")
        print("" if nat is None else nat.get("hostip", ""))
        break
PY
}

# A VM's extra data value, or nothing when unset.
vbox_extra() {
  local out
  out="$(vbox_manage getextradata "$1" "$2" 2>/dev/null)" || return 0
  [[ "$out" == 'Value: '* ]] && printf '%s' "${out#Value: }"
  return 0
}

# The dummy interface that carries VM_SOURCE4, the address every NAT adapter
# is bound to (see config/firewall/tkoc.nft).
VM_IFACE=tkoc-vm0

vm_source_present() {
  ip -4 -o addr show dev "$VM_IFACE" 2>/dev/null | grep -Fq " $VM_SOURCE4/"
}

# The role tkoc lab gave a VM: gateway, member, or nothing.
TKOC_LAB_ROLE_KEY=tkoc/lab/role
# shellcheck disable=SC2034  # used by tools/vm-net.sh and tools/lab.sh
TKOC_LAB_UPLINK_SLOT=1
tkoc_lab_role() { vbox_extra "$1" "$TKOC_LAB_ROLE_KEY"; }
