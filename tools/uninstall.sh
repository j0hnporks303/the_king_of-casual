#!/usr/bin/env bash
# tools/uninstall.sh -- take tkoc off this machine.
#
# Deleting the checkout is not enough on its own: the nftables policy is loaded
# at boot by nftables.service, the sysctl file is read by systemd-sysctl, the
# dispatcher runs on every network change, and every service this repo disabled
# stays disabled. Removing the repo alone leaves a machine still enforcing
# settings with nothing left to turn them off.
#
# Order matters. Anything that re-applies policy is stopped FIRST.
#
#   1. persistence      the NetworkManager dispatcher, the ClamAV timer
#   2. firewall         drop the tkoc table, remove the include, restore firewalld
#   3. kernel           remove the sysctl policy and the VM module block
#   4. services         nothing is re-enabled automatically -- see below
#   5. command          the ~/.local/bin/tkoc symlink and the root-owned copies
#
# The checkout is never deleted; that is yours to remove.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd -P)"
# shellcheck source=../stages/lib/common.sh
source "$REPO_ROOT/stages/lib/common.sh"
# shellcheck source=../stages/lib/state.sh
source "$REPO_ROOT/stages/lib/state.sh"
# shellcheck source=../stages/lib/persistence.sh
source "$REPO_ROOT/stages/lib/persistence.sh"

APPLY=disabled
LIVE_NFT="${TKOC_TEST_ROOT:-}/etc/nftables/tkoc.nft"
LIVE_SYSCTL="${TKOC_TEST_ROOT:-}/etc/sysctl.d/60-tkoc-hardening.conf"
NFT_SYSCONFIG="${TKOC_TEST_ROOT:-}/etc/sysconfig/nftables.conf"
VM_BLOCK="${TKOC_TEST_ROOT:-}/etc/modprobe.d/tkoc-vm-block.conf"
BIN_LINK="${TKOC_BIN_DIR:-$HOME/.local/bin}/tkoc"
ROOT_LIBEXEC="${TKOC_TEST_ROOT:-}/usr/local/libexec/tkoc"
ROOT_SBIN="${TKOC_TEST_ROOT:-}/usr/local/sbin"

usage() {
  cat <<'HELP'
uninstall -- show, or undo, everything tkoc wrote outside its own directory

Usage:
  tkoc uninstall            Report what would be undone; change nothing
  tkoc uninstall --apply    Actually undo it

Removes the firewall policy and its boot include, the sysctl policy, the
`tkoc vm off` module block and unit masks, the network-watch dispatcher, the
ClamAV timer, the root-owned tool copies and the command symlink, and restores
firewalld to the state a snapshot recorded.

It does NOT re-enable services that privacy categories disabled. Turning sshd,
Avahi, Bluetooth and Samba back on wholesale is a bigger change than removing
this tool, and some of them were probably off before you ever ran it. Restore a
snapshot for that:  tkoc state restore <id>

The checkout itself is left alone.
HELP
}

step() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }
item() { printf '  %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply) APPLY=enabled; shift ;;
    help|--help|-h) usage; exit 0 ;;
    *) tkoc_parse_safety_flag "$1" || die "uninstall: unknown option: $1"; shift ;;
  esac
done
tkoc_bool_enabled TKOC_DRY_RUN disabled && APPLY=disabled

if [[ "$APPLY" != enabled ]]; then
  log "report only. Re-run with --apply to actually undo this."
fi

do_it() {
  [[ "$APPLY" == enabled ]] || return 0
  "$@"
}

step "1. Persistence"
if [[ -f "$TKOC_DISPATCHER_DIR/90-tkoc-network-watch" ]]; then
  item "remove the NetworkManager dispatcher"
  do_it bash "$SCRIPT_DIR/network-watch.sh" uninstall
else
  item "no network-watch dispatcher installed"
fi
_timer="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/tkoc-clamav.timer"
if [[ -f "$_timer" ]]; then
  item "remove the daily ClamAV timer"
  if [[ "$APPLY" == enabled ]]; then
    # A staged uninstall must never control the real user's systemd instance.
    if [[ -z "${TKOC_TEST_ROOT:-}" ]]; then
      systemctl --user disable --now tkoc-clamav.timer >/dev/null 2>&1 || true
    fi
    rm -f -- "$_timer" "${_timer%.timer}.service"
    if [[ -z "${TKOC_TEST_ROOT:-}" ]]; then
      systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
  fi
else
  item "no ClamAV timer installed"
fi
unset _timer

step "2. Firewall"
# /etc/nftables is 0700 root, so a plain [[ -f ]] told every ordinary user "no
# firewall policy installed" while it was loaded -- and the uninstall then left
# both the file and the live table behind. A report never prompts for sudo; an
# --apply run asks, since it is about to use it anyway.
_probe=quiet
[[ "$APPLY" == enabled ]] && _probe=prompting
case "$(root_path_state "$LIVE_NFT" "$_probe")" in
  present)
    item "remove $LIVE_NFT and drop the tkoc_host table"
    if [[ "$APPLY" == enabled ]]; then
      if [[ -e "$LIVE_NFT" ]]; then
        run_root_path "$LIVE_NFT" rm -f -- "$LIVE_NFT"
      else
        run_root rm -f -- "$LIVE_NFT"
      fi
    fi
    if [[ "$APPLY" == enabled && -z "${TKOC_TEST_ROOT:-}" ]] && command -v nft >/dev/null 2>&1; then
      run_root nft delete table inet tkoc_host >/dev/null 2>&1 || true
    fi
    ;;
  absent)
    item "no firewall policy installed"
    ;;
  *)
    item "cannot see inside $(dirname -- "$LIVE_NFT") without sudo; the firewall policy may be installed"
    if [[ "$APPLY" == enabled ]]; then
      warn "could not check $LIVE_NFT, so it and the live tkoc_host table were left in place"
    else
      item "  --apply asks for sudo and checks; or look yourself: sudo ls -l $(dirname -- "$LIVE_NFT")"
    fi
    ;;
esac
unset _probe
# 0600 root:root on Fedora: read it the way everything else does, or this
# aborts the uninstall part way through with "Permission denied". A report
# reads it only with a cached credential, never with a password prompt.
_sysconf_body=""
_sysconf_reader=read_root_file_quiet
[[ "$APPLY" == enabled ]] && _sysconf_reader=read_root_file
if [[ -f "$NFT_SYSCONFIG" ]] && _sysconf_body="$("$_sysconf_reader" "$NFT_SYSCONFIG")" \
  && grep -Fq '# >>> tkoc >>>' <<<"$_sysconf_body"; then
  item "remove the tkoc include from $NFT_SYSCONFIG"
  if [[ "$APPLY" == enabled ]]; then
    _tmp="$(mktemp "${TMPDIR:-/tmp}/tkoc-uninst.XXXXXX")"
    printf '%s\n' "$_sysconf_body" \
      | awk '/# >>> tkoc >>>/ { skip=1; next } /# <<< tkoc <<</ { skip=0; next } !skip' \
      > "$_tmp"
    run_root_path "$NFT_SYSCONFIG" install -m "$(existing_mode "$NFT_SYSCONFIG" 0600)" \
      -- "$_tmp" "$NFT_SYSCONFIG"
    rm -f -- "$_tmp"; unset _tmp
  fi
elif [[ -f "$NFT_SYSCONFIG" && -z "$_sysconf_body" ]]; then
  item "cannot read $NFT_SYSCONFIG without privilege; re-run with sudo to clear the include"
else
  item "no tkoc include in $NFT_SYSCONFIG"
fi
unset _sysconf_body _sysconf_reader
if [[ -z "${TKOC_TEST_ROOT:-}" ]] \
  && command -v systemctl >/dev/null 2>&1 \
  && [[ "$(systemctl is-enabled firewalld.service 2>/dev/null || true)" == masked* ]]; then
  item "firewalld is masked; unmask it"
  do_it run_root systemctl unmask firewalld.service
  item "NOTE: firewalld is left stopped. Start it yourself if you want it back:"
  item "      sudo systemctl enable --now firewalld"
fi

step "3. Kernel policy"
if [[ -f "$LIVE_SYSCTL" ]]; then
  item "remove $LIVE_SYSCTL"
  do_it run_root_path "$LIVE_SYSCTL" rm -f -- "$LIVE_SYSCTL"
  item "NOTE: the values it set stay in the running kernel until you reboot,"
  item "      or restore a snapshot that recorded the originals."
  if [[ "$APPLY" == enabled && -z "${TKOC_TEST_ROOT:-}" ]]; then
    run_root systemctl restart systemd-sysctl.service >/dev/null 2>&1 || true
  fi
else
  item "no sysctl policy installed"
fi
# `tkoc vm off` blocks VM kernel modules and masks the VM units. Left behind,
# that keeps VMs impossible with nothing installed that can switch it back.
if [[ -f "$VM_BLOCK" ]]; then
  item "remove $VM_BLOCK and unmask the VM units (tkoc vm host on)"
  do_it bash "$REPO_ROOT/tools/vm-host.sh" on
else
  item "no VM module block installed"
fi
# `tkoc vm on` gives VirtualBox guests their own source address on tkoc-vm0.
# Without the policy it is just an unused interface, but it is tkoc's, so it
# goes. VMs stay bound to it and are offline until rebound or unbound.
if [[ -z "${TKOC_TEST_ROOT:-}" ]] && command -v nmcli >/dev/null 2>&1 \
  && nmcli -t -f NAME connection show 2>/dev/null | grep -Fqx tkoc-vm0; then
  item "remove the tkoc-vm0 interface VirtualBox guests leave from"
  item "  VMs bound to it have no network until unbound, per VM and NAT adapter N:"
  item "    VBoxManage modifyvm <vm> --nat-bind-ipN="
  do_it run_root nmcli connection delete tkoc-vm0
else
  item "no tkoc-vm0 interface"
fi
_vm_dns="${TKOC_TEST_ROOT:-}/etc/systemd/resolved.conf.d/91-tkoc-vm-dns.conf"
if [[ -f "$_vm_dns" ]]; then
  item "remove the resolved listener for VirtualBox guest DNS"
  do_it run_root rm -f -- "$_vm_dns"
fi
unset _vm_dns
# tkoc lab changes only VirtualBox settings, which are yours and stay. They are
# listed so a lab VM is not mistaken for an ordinary one later.
if [[ -z "${TKOC_TEST_ROOT:-}" ]] && command -v VBoxManage >/dev/null 2>&1; then
  while IFS= read -r _lab_line; do
    [[ "$_lab_line" =~ ^\"(.*)\"\ \{([[:xdigit:]-]{36})\}$ ]] || continue
    case "$(VBoxManage getextradata "${BASH_REMATCH[2]}" tkoc/lab/role 2>/dev/null)" in
      'Value: gateway'|'Value: member')
        item "VirtualBox lab VM ${BASH_REMATCH[1]} keeps its lab settings (tkoc lab remove ${BASH_REMATCH[1]} undoes them)" ;;
    esac
  done < <(VBoxManage list vms 2>/dev/null)
  unset _lab_line
fi

step "4. Services"
item "nothing is re-enabled automatically, on purpose."
item "to put the disabled services back exactly as they were:"
item "    tkoc state list"
item "    tkoc state restore <id>"

step "5. Command and root-owned copies"
# Only remove the link if it points into THIS checkout. ~/.local/bin/tkoc is a
# name the macOS edition uses too, and removing somebody else's working command
# because it happens to share a filename is not an uninstall, it is damage.
if [[ -L "$BIN_LINK" ]]; then
  _dest="$(readlink -f -- "$BIN_LINK" 2>/dev/null || readlink -- "$BIN_LINK")"
  if [[ "$_dest" == "$REPO_ROOT"/* ]]; then
    item "remove $BIN_LINK -> $_dest"
    do_it rm -f -- "$BIN_LINK"
  else
    item "leaving $BIN_LINK alone: it points at $_dest, outside this checkout"
  fi
  unset _dest
else
  item "no command symlink at $BIN_LINK"
fi
for _f in "$ROOT_SBIN/tkoc-downlock" "$ROOT_SBIN/tkoc-lockdown" "$ROOT_SBIN/tkoc-apply"; do
  if [[ -e "$_f" ]]; then
    item "remove $_f"
    do_it run_root_path "$_f" rm -f -- "$_f"
  fi
done
unset _f
if [[ -d "$ROOT_LIBEXEC" ]]; then
  item "remove $ROOT_LIBEXEC"
  do_it run_root_path "$ROOT_LIBEXEC" rm -rf -- "$ROOT_LIBEXEC"
fi

printf '\n'
if [[ "$APPLY" == enabled ]]; then
  log "tkoc removed from this machine."
else
  log "nothing was changed. Re-run with --apply to do it."
fi
log "the checkout at $REPO_ROOT was left alone; delete it yourself if you want it gone."
log "recovery snapshots under $TKOC_SNAPSHOT_ROOT were kept."
