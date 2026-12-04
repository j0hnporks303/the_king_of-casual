#!/usr/bin/env bash
# config/lab/lab-gateway.sh -- runs INSIDE the tkoc lab gateway VM (REMnux).
#
# `tkoc lab gateway` on the host puts this script and lab.env on a CD image
# and attaches it to the gateway. Inside the gateway, as root:
#
#   mount -o ro /dev/sr0 /mnt && bash /mnt/lab-gateway.sh install
#
# The gateway has two adapters: the uplink (VirtualBox NAT, bound off the
# host's LAN by tkoc) and the lab network (a VirtualBox internal network that
# the lab VMs sit on). The host decides which internet the lab gets by
# plugging the uplink's virtual cable in or out (tkoc lab uplink on|off), and
# this gateway follows the cable:
#
#   cable out  fake internet: every lab connection, to any address and port,
#              is answered here by INetSim; any name resolves to this gateway
#   cable in   real internet: lab traffic is routed and masqueraded out of the
#              uplink, private ranges refused; DNS goes to the uplink's resolver
#   stopped    sealed: nothing from the lab is answered or forwarded
#
# The cable is the authority: with it out, nothing can reach the internet,
# whatever this gateway does.
set -Eeuo pipefail

SELF="$(readlink -f -- "${BASH_SOURCE[0]}")"
HERE="$(dirname -- "$SELF")"
PREFIX=/usr/local/sbin/tkoc-lab-gw
CONF_DIR=/etc/tkoc-lab
RUN_DIR=/run/tkoc-lab
STATE_DIR=/var/lib/tkoc-lab
UNIT_DIR=/etc/systemd/system
UDEV_RULE=/etc/udev/rules.d/90-tkoc-lab.rules
NETWORKD_FILE=/etc/systemd/network/05-tkoc-lab.network
UNITS=(tkoc-lab-gw.service tkoc-lab-inetsim.service tkoc-lab-dhcp.service)
CHAINS=("nat TKOC-LAB-PRE PREROUTING" "nat TKOC-LAB-POST POSTROUTING"
        "filter TKOC-LAB-IN INPUT" "filter TKOC-LAB-FWD FORWARD")
PRIVATE4="0.0.0.0/8,10.0.0.0/8,100.64.0.0/10,127.0.0.0/8,169.254.0.0/16,172.16.0.0/12,192.168.0.0/16,224.0.0.0/3"

say() { printf '[tkoc-lab] %s\n' "$*"; }
die() { printf '[tkoc-lab][error] %s\n' "$*" >&2; exit 1; }
need_root() { [[ $EUID -eq 0 ]] || die "run as root (sudo bash $SELF $*)"; }

load_env() {
  local env="$1"
  [[ -r "$env" ]] || die "missing $env"
  # Only the keys this script knows, each checked: the file came from the host.
  local key value
  while IFS='=' read -r key value; do
    case "$key" in
      LAB_MAC|UPLINK_MAC)
        [[ "$value" =~ ^([0-9a-f]{2}:){5}[0-9a-f]{2}$ ]] || die "bad $key in $env" ;;
      LAB_IP|UPLINK_DNS|DHCP_FIRST|DHCP_LAST)
        [[ "$value" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || die "bad $key in $env" ;;
      LAB_PREFIX) [[ "$value" =~ ^(8|16|24)$ ]] || die "bad $key in $env" ;;
      ''|'#'*) continue ;;
      *) die "unknown key $key in $env" ;;
    esac
    printf -v "$key" '%s' "$value"
  done < "$env"
  for key in LAB_MAC UPLINK_MAC LAB_IP LAB_PREFIX UPLINK_DNS DHCP_FIRST DHCP_LAST; do
    [[ -n "${!key:-}" ]] || die "$env has no $key"
  done
  LAB_NET="$LAB_IP/$LAB_PREFIX"
}

iface_by_mac() {
  local dev
  for dev in /sys/class/net/*; do
    [[ "$(cat "$dev/address" 2>/dev/null)" == "$1" ]] && { basename -- "$dev"; return 0; }
  done
  return 1
}

find_ifaces() {
  LAB_IF="$(iface_by_mac "$LAB_MAC")" || die "no interface has the lab MAC $LAB_MAC"
  UP_IF="$(iface_by_mac "$UPLINK_MAC")" || die "no interface has the uplink MAC $UPLINK_MAC"
}

carrier() { [[ "$(cat "/sys/class/net/$UP_IF/carrier" 2>/dev/null)" == 1 ]]; }

# ── Firewall ────────────────────────────────────────────────────
#
# Own chains, jumped to first from the built-in ones, so other tools on this
# machine (ufw, Docker) keep theirs. Each table is replaced in one commit.

ensure_jumps() {
  local entry table chain hook
  for entry in "${CHAINS[@]}"; do
    read -r table chain hook <<<"$entry"
    iptables -w -t "$table" -C "$hook" -j "$chain" 2>/dev/null \
      || iptables -w -t "$table" -I "$hook" 1 -j "$chain"
  done
}

ports_on_lab() { # tcp|udp -> the ports something listens on at LAB_IP
  local flag=t; [[ "$1" == udp ]] && flag=u
  ss -Hl"$flag"n 2>/dev/null | awk -v ip="$LAB_IP" '{ n = split($4, a, ":"); if (substr($4, 1, length(ip) + 1) == ip ":") print a[n] }' | sort -n -u
}

rules_for() { # sealed|fake|real
  local mode="$1" p proto ports catchall
  printf '*nat\n:TKOC-LAB-PRE - [0:0]\n:TKOC-LAB-POST - [0:0]\n-F TKOC-LAB-PRE\n-F TKOC-LAB-POST\n'
  if [[ "$mode" != sealed ]]; then
    printf -- '-A TKOC-LAB-PRE -i %s -m addrtype --dst-type BROADCAST -j RETURN\n' "$LAB_IF"
    printf -- '-A TKOC-LAB-PRE -i %s -m addrtype --dst-type MULTICAST -j RETURN\n' "$LAB_IF"
    printf -- '-A TKOC-LAB-PRE -i %s -p udp --dport 67 -j RETURN\n' "$LAB_IF"
  fi
  case "$mode" in
    fake)
      # Every port INetSim serves keeps its port; anything else goes to its
      # dummy service on port 1 when that runs, so unknown protocols are logged.
      for proto in tcp udp; do
        ports="$(ports_on_lab "$proto")"
        catchall=""
        for p in $ports; do
          if [[ "$p" == 1 ]]; then catchall=" --to-ports 1"; continue; fi
          printf -- '-A TKOC-LAB-PRE -i %s -p %s --dport %s -j REDIRECT\n' "$LAB_IF" "$proto" "$p"
        done
        printf -- '-A TKOC-LAB-PRE -i %s -p %s -j REDIRECT%s\n' "$LAB_IF" "$proto" "$catchall"
      done
      printf -- '-A TKOC-LAB-PRE -i %s -p icmp -j DNAT --to-destination %s\n' "$LAB_IF" "$LAB_IP"
      ;;
    real)
      for proto in udp tcp; do
        printf -- '-A TKOC-LAB-PRE -i %s -p %s --dport 53 -j DNAT --to-destination %s\n' "$LAB_IF" "$proto" "$UPLINK_DNS"
      done
      printf -- '-A TKOC-LAB-POST -s %s -o %s -j MASQUERADE\n' "$LAB_NET" "$UP_IF"
      ;;
  esac
  printf 'COMMIT\n*filter\n:TKOC-LAB-IN - [0:0]\n:TKOC-LAB-FWD - [0:0]\n-F TKOC-LAB-IN\n-F TKOC-LAB-FWD\n'
  if [[ "$mode" != sealed ]]; then
    printf -- '-A TKOC-LAB-IN -i %s -p udp --dport 67 -j ACCEPT\n' "$LAB_IF"
    printf -- '-A TKOC-LAB-IN -i %s -p icmp -j ACCEPT\n' "$LAB_IF"
  fi
  case "$mode" in
    fake)
      for proto in tcp udp; do
        for p in $(ports_on_lab "$proto"); do
          printf -- '-A TKOC-LAB-IN -i %s -p %s --dport %s -j ACCEPT\n' "$LAB_IF" "$proto" "$p"
        done
      done
      ;;
    real)
      printf -- '-A TKOC-LAB-IN -i %s -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT\n' "$LAB_IF"
      printf -- '-A TKOC-LAB-FWD -i %s -o %s -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT\n' "$UP_IF" "$LAB_IF"
      for proto in udp tcp; do
        printf -- '-A TKOC-LAB-FWD -i %s -o %s -d %s -p %s --dport 53 -j ACCEPT\n' "$LAB_IF" "$UP_IF" "$UPLINK_DNS" "$proto"
      done
      printf -- '-A TKOC-LAB-FWD -i %s -d %s -j DROP\n' "$LAB_IF" "$PRIVATE4"
      printf -- '-A TKOC-LAB-FWD -i %s -o %s -j ACCEPT\n' "$LAB_IF" "$UP_IF"
      ;;
  esac
  printf -- '-A TKOC-LAB-IN -i %s -j DROP\n' "$LAB_IF"
  printf -- '-A TKOC-LAB-FWD -i %s -j DROP\n-A TKOC-LAB-FWD -o %s -j DROP\nCOMMIT\n' "$LAB_IF" "$LAB_IF"
}

apply_mode() {
  local mode="$1"
  # Forwarding goes off before the rules change, and on only after.
  [[ "$mode" == real ]] || sysctl -qw net.ipv4.ip_forward=0
  rules_for "$mode" | iptables-restore -w --noflush
  ensure_jumps
  # Flows already forwarded die on the forward chain's drop when this leaves real.
  [[ "$mode" == real ]] && sysctl -qw net.ipv4.ip_forward=1
  mkdir -p "$RUN_DIR"
  printf '%s\n' "$mode" > "$RUN_DIR/mode"
}

# ── Service entry points ────────────────────────────────────────

cmd_iface() {
  load_env "$CONF_DIR/lab.env"; find_ifaces
  mkdir -p "$RUN_DIR" "$STATE_DIR"
  apply_mode sealed
  sysctl -qw "net.ipv6.conf.$LAB_IF.disable_ipv6=1" || true
  ip link set "$LAB_IF" up
  ip -4 addr replace "$LAB_NET" dev "$LAB_IF"
  local user=nobody
  id dnsmasq >/dev/null 2>&1 && user=dnsmasq
  cat > "$RUN_DIR/dnsmasq.conf" <<EOF
# Generated by tkoc-lab-gw: DHCP only for the lab network.
port=0
interface=$LAB_IF
bind-interfaces
except-interface=lo
no-resolv
no-hosts
user=$user
log-facility=-
dhcp-authoritative
dhcp-range=$DHCP_FIRST,$DHCP_LAST,12h
dhcp-option=option:router,$LAB_IP
dhcp-option=option:dns-server,$LAB_IP
dhcp-leasefile=$STATE_DIR/dnsmasq.leases
EOF
  touch "$STATE_DIR/dnsmasq.leases"
}

cmd_run() {
  load_env "$CONF_DIR/lab.env"; find_ifaces
  trap 'apply_mode sealed; exit 0' TERM INT
  local last="" mode sig
  while :; do
    mode=fake; carrier && mode=real
    sig="$mode"
    [[ "$mode" == fake ]] && sig+=" tcp:$(ports_on_lab tcp | tr '\n' ,) udp:$(ports_on_lab udp | tr '\n' ,)"
    if [[ "$sig" != "$last" ]]; then
      apply_mode "$mode"
      case "$mode" in
        fake) say "uplink unplugged: FAKE internet ($sig)" ;;
        real) say "uplink plugged: REAL internet through $UP_IF" ;;
      esac
      last="$sig"
    fi
    ensure_jumps
    sleep 2 & wait $!
  done
}

cmd_seal() {
  load_env "$CONF_DIR/lab.env"; find_ifaces
  apply_mode sealed
  say "sealed: nothing from the lab is answered or forwarded"
}

# The rules a mode loads, printed; needs no root. TKOC_LAB_IF and
# TKOC_LAB_UPLINK_IF name the interfaces when this is not the gateway.
cmd_rules() {
  local mode="${1:-}" env="${2:-$CONF_DIR/lab.env}"
  case "$mode" in sealed|fake|real) ;; *) die "Usage: rules sealed|fake|real [lab.env]" ;; esac
  load_env "$env"
  if [[ -n "${TKOC_LAB_IF:-}" && -n "${TKOC_LAB_UPLINK_IF:-}" ]]; then
    LAB_IF="$TKOC_LAB_IF" UP_IF="$TKOC_LAB_UPLINK_IF"
  else
    find_ifaces
  fi
  rules_for "$mode"
}

cmd_status() {
  load_env "$CONF_DIR/lab.env"; find_ifaces
  local mode
  mode="$(cat "$RUN_DIR/mode" 2>/dev/null || printf 'unknown (service not running?)')"
  printf 'lab network:  %s on %s\n' "$LAB_NET" "$LAB_IF"
  printf 'uplink:       %s, cable %s\n' "$UP_IF" "$(carrier && printf in || printf out)"
  printf 'mode:         %s\n' "$mode"
  printf 'forwarding:   %s\n' "$(sysctl -n net.ipv4.ip_forward)"
  printf 'fake tcp:     %s\n' "$(ports_on_lab tcp | tr '\n' ' ')"
  printf 'fake udp:     %s\n' "$(ports_on_lab udp | tr '\n' ' ')"
  printf 'services:     '; systemctl is-active "${UNITS[@]}" | tr '\n' ' '; printf '\n'
  printf 'leases:\n'; sed 's/^/  /' "$STATE_DIR/dnsmasq.leases" 2>/dev/null || true
}

# ── Install and uninstall ───────────────────────────────────────

write_units() {
  local inetsim="$1" dnsmasq="$2"
  cat > "$UNIT_DIR/tkoc-lab-gw.service" <<EOF
[Unit]
Description=tkoc lab gateway: fake or real internet for the lab network
After=network-pre.target
Wants=network-pre.target

[Service]
Type=simple
ExecStartPre=$PREFIX iface
ExecStart=$PREFIX run
ExecStopPost=$PREFIX seal
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
  cat > "$UNIT_DIR/tkoc-lab-inetsim.service" <<EOF
[Unit]
Description=tkoc lab: INetSim, the lab's fake internet
After=tkoc-lab-gw.service
Wants=tkoc-lab-gw.service

[Service]
Type=simple
ExecStartPre=-/bin/rm -f /var/run/inetsim.pid
ExecStart=$inetsim --config=$CONF_DIR/inetsim.conf
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  cat > "$UNIT_DIR/tkoc-lab-dhcp.service" <<EOF
[Unit]
Description=tkoc lab: DHCP for the lab network
After=tkoc-lab-gw.service
Wants=tkoc-lab-gw.service

[Service]
Type=simple
ExecStart=$dnsmasq --keep-in-foreground --conf-file=$RUN_DIR/dnsmasq.conf
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
}

cmd_install() {
  need_root install
  load_env "$HERE/lab.env"; find_ifaces
  local inetsim dnsmasq missing=""
  inetsim="$(command -v inetsim || true)"
  dnsmasq="$(command -v dnsmasq || true)"
  for tool in ip ss iptables iptables-restore sysctl systemctl; do
    command -v "$tool" >/dev/null 2>&1 || missing+=" $tool"
  done
  [[ -n "$inetsim" ]] || missing+=" inetsim"
  [[ -n "$dnsmasq" ]] || missing+=" dnsmasq"
  if [[ -n "$missing" ]]; then
    die "missing:$missing. Plug the uplink in from the host (tkoc lab uplink on), then: sudo apt install${missing/dnsmasq/ dnsmasq-base}; unplug it again after"
  fi
  [[ -r /etc/inetsim/inetsim.conf ]] || die "no /etc/inetsim/inetsim.conf to start from"
  if systemctl is-active --quiet dnsmasq.service 2>/dev/null; then
    die "dnsmasq.service is running and would hold port 53 everywhere; sudo systemctl disable --now dnsmasq, then retry"
  fi

  install -d -m 0755 "$CONF_DIR" "$STATE_DIR"
  install -m 0755 -- "$SELF" "$PREFIX"
  install -m 0644 -- "$HERE/lab.env" "$CONF_DIR/lab.env"

  # INetSim's own config, bound to the lab address and answering every name
  # with it, so whatever a sample looks up, it connects back here.
  { grep -Ev '^[[:space:]]*(service_bind_address|dns_default_ip)[[:space:]]' /etc/inetsim/inetsim.conf
    printf '\n# tkoc lab\nservice_bind_address %s\ndns_default_ip %s\n' "$LAB_IP" "$LAB_IP"
  } > "$CONF_DIR/inetsim.conf"

  # Nothing else may configure the lab adapter.
  printf 'ACTION=="add|change", SUBSYSTEM=="net", ATTR{address}=="%s", ENV{NM_UNMANAGED}="1"\n' "$LAB_MAC" > "$UDEV_RULE"
  if [[ -d /etc/systemd/network ]]; then
    printf '[Match]\nMACAddress=%s\n\n[Link]\nUnmanaged=yes\n' "$LAB_MAC" > "$NETWORKD_FILE"
    systemctl is-active --quiet systemd-networkd 2>/dev/null && networkctl reload 2>/dev/null || true
  fi
  command -v nmcli >/dev/null 2>&1 && nmcli device set "$LAB_IF" managed no 2>/dev/null || true

  # REMnux's own INetSim would hold the same ports.
  if systemctl list-unit-files inetsim.service >/dev/null 2>&1; then
    systemctl disable --now inetsim.service >/dev/null 2>&1 || true
  fi

  write_units "$inetsim" "$dnsmasq"
  systemctl daemon-reload
  systemctl enable --now "${UNITS[@]}"
  sleep 3
  say "installed. The host's cable decides the lab's internet:"
  say "  tkoc lab uplink off  -> fake (INetSim)    tkoc lab uplink on -> real"
  cmd_status
}

cmd_uninstall() {
  need_root uninstall
  local entry table chain hook
  systemctl disable --now "${UNITS[@]}" >/dev/null 2>&1 || true
  sysctl -qw net.ipv4.ip_forward=0
  for entry in "${CHAINS[@]}"; do
    read -r table chain hook <<<"$entry"
    while iptables -w -t "$table" -D "$hook" -j "$chain" 2>/dev/null; do :; done
    iptables -w -t "$table" -F "$chain" 2>/dev/null || true
    iptables -w -t "$table" -X "$chain" 2>/dev/null || true
  done
  rm -f -- "${UNITS[@]/#/$UNIT_DIR/}" "$UDEV_RULE" "$NETWORKD_FILE" "$PREFIX"
  rm -rf -- "$CONF_DIR" "$RUN_DIR" "$STATE_DIR"
  systemctl daemon-reload
  say "removed; the lab adapter is left unconfigured"
}

usage() {
  cat <<'HELP'
lab-gateway.sh -- the tkoc lab gateway, run inside the gateway VM as root

  install     Set up the gateway from lab.env next to this script
  status      Mode, interfaces, fake-service ports, DHCP leases
  rules MODE  Print the firewall rules for sealed, fake or real (no root needed)
  uninstall   Remove everything install added

Installed as /usr/local/sbin/tkoc-lab-gw; its services call iface, run and seal.
The host switches fake/real internet: tkoc lab uplink off|on.
HELP
}

case "${1:-help}" in
  install)   cmd_install ;;
  uninstall) cmd_uninstall ;;
  status)    cmd_status ;;
  rules)     shift; cmd_rules "$@" ;;
  iface)     need_root iface; cmd_iface ;;
  run)       need_root run; cmd_run ;;
  seal)      need_root seal; cmd_seal ;;
  help|--help|-h) usage ;;
  *) usage >&2; exit 2 ;;
esac
