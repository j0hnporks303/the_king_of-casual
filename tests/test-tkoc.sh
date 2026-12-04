#!/usr/bin/env bash
# tests/test-tkoc.sh -- isolated install and rollback, touching nothing real.
#
# Everything happens inside TKOC_TEST_ROOT (a sandbox tree) and a throwaway
# HOME/XDG. The firewall stage detects TKOC_TEST_ROOT and stages files without
# activating anything, so this exercises the real rendering, validation,
# install, and snapshot paths on a machine that has no nft, dnf, or systemd.
set -Eeuo pipefail

TEST_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="$(cd -- "$TEST_DIR/.." && pwd -P)"
TEST_AREA="$(mktemp -d "${TMPDIR:-/tmp}/tkoc-test.XXXXXX")"
trap 'rm -rf -- "$TEST_AREA"' EXIT

fail() { printf 'not ok - %s\n' "$*" >&2; exit 1; }
ok()   { printf 'ok - %s\n' "$*"; }

assert_file()  { [[ -f "$1" ]] || fail "missing file: $1"; }
assert_grep()  { grep -qE "$1" "$2" || fail "$3"; }
refute_grep()  { grep -qE "$1" "$2" && fail "$3"; return 0; }

export TKOC_TEST_ROOT="$TEST_AREA/root"
# The user-scoped commands (dotfiles, theme, state) never consult
# TKOC_TEST_ROOT, so they are sandboxed by overriding HOME and both XDG
# variables. An ambient XDG_CONFIG_HOME in the developer's own shell must never
# leak through into this run.
export HOME="$TEST_AREA/home"
export XDG_CONFIG_HOME="$HOME/.config"
export XDG_STATE_HOME="$HOME/.local/state"
export TKOC_STATE_HOME="$XDG_STATE_HOME/tkoc"
mkdir -p "$HOME" "$XDG_CONFIG_HOME" "$XDG_STATE_HOME" "$TKOC_TEST_ROOT"

# ── Nothing here may change the real system ─────────────────────
#
# A system command run without sudo goes to polkit, and polkit opens a password
# window per call. Stand-ins for the commands that can do that pass read-only
# queries through to the real tool and record anything else without running
# it. The suite fails at the end, naming the calls, if any were recorded.
GUARD_BIN="$TEST_AREA/guard-bin"
ESCALATIONS="$TEST_AREA/escalations"
mkdir -p "$GUARD_BIN"
: > "$ESCALATIONS"
for _tool in systemctl nmcli resolvectl firewall-cmd pkexec; do
  _real="$(command -v "$_tool" 2>/dev/null || true)"
  printf '#!/usr/bin/env bash\ntool=%q real=%q log=%q\n' "$_tool" "$_real" "$ESCALATIONS" > "$GUARD_BIN/$_tool"
  cat >> "$GUARD_BIN/$_tool" <<'GUARD'
read_only=no verb="" count=0
for arg in "$@"; do
  [[ "$arg" == --user ]] && read_only=yes
  [[ "$arg" == -* ]] && continue
  [[ -n "$verb" ]] || verb="$arg"
  count=$((count + 1))
done
case "$tool" in
  systemctl)
    case "$verb" in
      ""|is-active|is-enabled|is-failed|is-system-running|list-units|list-unit-files|list-sockets|list-timers|show|cat|status)
        read_only=yes ;;
    esac ;;
  nmcli)
    read_only=yes
    for arg in "$@"; do
      case "$arg" in add|modify|delete|up|down|reapply|connect|disconnect|reload|load|import|networking|radio) read_only=no ;; esac
    done ;;
  resolvectl)
    case "$verb" in
      ""|status|query|statistics|show-cache|show-server-state) read_only=yes ;;
      dns|domain|default-route|llmnr|mdns|dnssec|dnsovertls|nta) (( count <= 2 )) && read_only=yes ;;
    esac ;;
  firewall-cmd)
    read_only=yes
    for arg in "$@"; do
      case "$arg" in --state|--get-*|--list-*|--query-*) ;; *) read_only=no ;; esac
    done ;;
esac
[[ "$read_only" == yes && -n "$real" ]] && exec "$real" "$@"
printf '%s %s\n' "$tool" "$*" >> "$log"
[[ "$tool" != pkexec ]]
GUARD
  chmod +x "$GUARD_BIN/$_tool"
done
unset _tool _real
export PATH="$GUARD_BIN:$PATH"

TKOC="$PROJECT_ROOT/tools/tkoc.sh"

# ── Help and dispatch ───────────────────────────────────────────

bash "$TKOC" help > "$TEST_AREA/help.out"
assert_grep 'tkoc harden <level>' "$TEST_AREA/help.out" "top-level help does not list harden"
assert_grep 'tkoc state list' "$TEST_AREA/help.out" "top-level help does not list state"
assert_grep 'tkoc privacy <level>' "$TEST_AREA/help.out" "top-level help does not list privacy"
ok "top-level help lists the main commands"

bash "$TKOC" firewall help > "$TEST_AREA/fw-help.out"
assert_grep 'tkoc firewall lockdown' "$TEST_AREA/fw-help.out" "firewall help does not show the lockdown tier"
assert_grep '\-\-ssh-source' "$TEST_AREA/fw-help.out" "firewall help does not document --ssh-source"
assert_grep '\-\-keep-firewalld' "$TEST_AREA/fw-help.out" "firewall help does not document --keep-firewalld"
ok "firewall help documents the flags the stage accepts"

bash "$TKOC" privacy help > "$TEST_AREA/pr-help.out"
assert_grep '\-\-categories' "$TEST_AREA/pr-help.out" "privacy help does not document --categories"
ok "privacy help documents --categories"

if bash "$TKOC" bogus >/dev/null 2>&1; then
  fail "an unknown command should exit non-zero"
fi
ok "an unknown command fails"

# ── Dispatcher routing ──────────────────────────────────────────
#
# Every command the help text advertises must actually reach its
# implementation. This exists because `tkoc wireguard` did not: the `wg`
# status alias shared a case arm with the stage name and silently swallowed
# it, so a documented command answered with a usage error instead of running.

routes_to() {
  local expected="$1"; shift
  local out="$TEST_AREA/route.out"
  if ! bash "$TKOC" "$@" --dry-run --allow-unsupported > "$out" 2>&1; then
    sed 's/^/    /' "$out" >&2
    fail "tkoc $* exited non-zero"
  fi
  grep -qF "$expected" "$out" || {
    sed 's/^/    /' "$out" >&2
    fail "tkoc $* did not reach $expected"
  }
}

# Bare stage names.
routes_to 'Running stage: base'      base
routes_to 'Firewall tier'            hardening
routes_to 'WireGuard'                wireguard
routes_to 'ClamAV'                   antivirus
routes_to 'theme'                    ricing
# ... and the same stages through `tkoc install`.
routes_to 'Running stage: base'      install base
routes_to 'Firewall tier'            install hardening
routes_to 'WireGuard'                install wireguard
routes_to 'ClamAV'                   install antivirus
routes_to 'Privacy hardening'        install privacy
ok "every stage is reachable both bare and through 'install'"

# `wg` must remain the status command, not the stage.
bash "$TKOC" wg show > "$TEST_AREA/wg.out" 2>&1 || fail "tkoc wg show failed"
assert_grep 'WireGuard status' "$TEST_AREA/wg.out" "tkoc wg show did not reach the status command"
ok "tkoc wg is the status command, distinct from the wireguard stage"

# Every command named in the top-level help must be dispatchable: it may fail
# for an environmental reason, but it must never answer "Unknown command".
while IFS= read -r verb; do
  out="$(bash "$TKOC" "$verb" --help 2>&1 || true)"
  grep -q "Unknown command: $verb" <<<"$out" && fail "tkoc $verb is advertised but not dispatched"
done < <(bash "$TKOC" help | awk '$1 == "tkoc" && $2 ~ /^[a-z]+$/ { print $2 }' | sort -u)
ok "every command in the help text is dispatched"

# ── Policy content ──────────────────────────────────────────────

NFT="$PROJECT_ROOT/config/firewall/tkoc.nft"
assert_grep 'udp dport \{ 137, 138, 1716, 1900, 27036, 5353, 5355 \}' "$NFT" \
  "LAN discovery ports are not in the template"
assert_grep 'ip protocol igmp' "$NFT" "IGMP is not in the template"
assert_grep 'policy drop;' "$NFT" "the template has no default-drop chain"
ok "the firewall template covers the documented surface"

# ── Staged install at each tier ─────────────────────────────────

stage_tier() {
  local tier="$1"; shift
  rm -rf "$TKOC_TEST_ROOT"; mkdir -p "$TKOC_TEST_ROOT"
  bash "$PROJECT_ROOT/stages/40-hardening.sh" "$tier" --yes --allow-unsupported "$@" \
    > "$TEST_AREA/$tier.out" 2>&1 \
    || { sed 's/^/    /' "$TEST_AREA/$tier.out" >&2; fail "staging tier $tier failed"; }
}

stage_tier vanilla
assert_file "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft"
assert_file "$TKOC_TEST_ROOT/etc/sysctl.d/60-tkoc-hardening.conf"
assert_file "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf"
assert_grep 'include "/etc/nftables/tkoc.nft"' "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf" \
  "the boot include was not wired up"
refute_grep '^\s+udp dport \{ 137, 138' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "vanilla must not drop LAN discovery"
ok "vanilla stages a policy and wires up the boot include"

stage_tier strong
assert_grep '^\s+udp dport \{ 137, 138' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "strong must drop LAN discovery"
assert_grep '^net\.ipv6\.conf\.all\.disable_ipv6 = 1' \
  "$TKOC_TEST_ROOT/etc/sysctl.d/60-tkoc-hardening.conf" \
  "strong must disable IPv6 at the kernel level"
refute_grep '^\s+ip daddr \$ALLOWED_DNS4' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "strong must not pin DNS"
ok "strong drops LAN discovery and disables IPv6"

stage_tier lockdown --dns 192.0.2.53
assert_grep '^define ALLOWED_DNS4 = \{ 192\.0\.2\.53 \}' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "the resolver was not rendered into the policy"
assert_grep '^\s+ip daddr \$ALLOWED_DNS4 udp dport 53 accept' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "lockdown must pin DNS"
assert_grep 'th dport 853' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "lockdown must drop DNS-over-TLS/QUIC"
ok "lockdown pins the resolver and drops encrypted DNS"

stage_tier lockdown --ipv6 enabled --dns '192.0.2.53#dns.example, 192.0.2.54,2001:db8::53#dns.example' \
  --dns-over-tls yes
assert_grep '^define ALLOWED_DNS4 = \{ 192\.0\.2\.53, 192\.0\.2\.54 \}' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "the IPv4 resolvers were not rendered into the policy"
assert_grep '^define ALLOWED_DNS6 = \{ 2001:db8::53 \}' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "the IPv6 resolver was not rendered into the policy"
assert_grep '^\s+ip6 daddr \$ALLOWED_DNS6 udp dport 53 accept' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "lockdown must pin IPv6 DNS"
assert_grep '^\s+ip daddr \$ALLOWED_DNS4 tcp dport 853 accept' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "--dns-over-tls must open 853 to the pinned resolvers"
ok "lockdown pins a dual-stack resolver list, with DNS-over-TLS to it on request"

# A resolver the firewall cannot pin must be refused before anything is staged.
for bad_dns in 1.1.1.1:53 'not-an-ip' '1.1.1.1#'; do
  if bash "$PROJECT_ROOT/stages/40-hardening.sh" lockdown --dns "$bad_dns" \
      --yes --allow-unsupported >/dev/null 2>&1; then
    fail "a malformed --dns was accepted: $bad_dns"
  fi
done
if bash "$PROJECT_ROOT/stages/40-hardening.sh" lockdown --dns 2001:db8::53 \
    --yes --allow-unsupported >/dev/null 2>&1; then
  fail "IPv6-only resolvers were accepted with IPv6 off"
fi
ok "resolvers the firewall cannot reach or pin are refused"

# ── Named resolvers reach systemd-resolved, and stay named ──────

LIVE_NFT="$TKOC_TEST_ROOT/etc/nftables/tkoc.nft"
RESOLVED_DROP_IN="$TKOC_TEST_ROOT/etc/systemd/resolved.conf.d/90-tkoc-lockdown.conf"
NEXTDNS_DNS_LINE='^DNS=45\.90\.28\.0#abc123\.dns\.nextdns\.io 45\.90\.30\.0#abc123\.dns\.nextdns\.io$'

stage_tier lockdown --nextdns abc123
assert_grep '^define ALLOWED_DNS4 = \{ 45\.90\.28\.0, 45\.90\.30\.0 \}' "$LIVE_NFT" \
  "--nextdns did not pin NextDNS's IPv4 resolvers"
refute_grep '^define ALLOWED_DNS6 = \{ 2a07' "$LIVE_NFT" \
  "--nextdns pinned IPv6 resolvers with IPv6 off"
assert_grep '^\s+ip daddr \$ALLOWED_DNS4 tcp dport 853 accept' "$LIVE_NFT" \
  "--nextdns must open 853 to NextDNS"
assert_file "$RESOLVED_DROP_IN"
assert_grep "$NEXTDNS_DNS_LINE" "$RESOLVED_DROP_IN" "resolved was not pointed at the NextDNS profile"
assert_grep '^DNSOverTLS=yes$' "$RESOLVED_DROP_IN" "--nextdns must turn on DNS-over-TLS in resolved"
assert_grep '^Domains=~\.$' "$RESOLVED_DROP_IN" "resolved must send every lookup to the pinned resolvers"
ok "--nextdns pins NextDNS over TLS, in the firewall and in resolved alike"

# Without the saved list this would re-detect the resolver from this machine's
# own resolvectl and pin it with 853 dropped.
bash "$PROJECT_ROOT/stages/40-hardening.sh" lockdown --yes --allow-unsupported \
  > "$TEST_AREA/keep.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/keep.out" >&2; fail "re-running lockdown without --dns failed"; }
assert_grep '^define ALLOWED_DNS4 = \{ 45\.90\.28\.0, 45\.90\.30\.0 \}' "$LIVE_NFT" \
  "a later run without --dns dropped the NextDNS pin"
assert_grep '^\s+ip daddr \$ALLOWED_DNS4 tcp dport 853 accept' "$LIVE_NFT" \
  "a later run without --dns closed 853 to NextDNS"
TKOC_CATEGORY_PARENT=enabled bash "$PROJECT_ROOT/stages/hardening/resolved.sh" \
  > "$TEST_AREA/resolved-keep.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/resolved-keep.out" >&2; fail "the resolved category failed"; }
assert_grep "$NEXTDNS_DNS_LINE" "$RESOLVED_DROP_IN" \
  "the privacy stage dropped the resolvers named last time"
assert_grep '^DNSOverTLS=yes$' "$RESOLVED_DROP_IN" \
  "the privacy stage turned DNS-over-TLS off for the resolvers named last time"
ok "later runs keep the resolvers named last time, in both stages"

stage_tier strong --nextdns abc123
assert_grep '^\s+ip daddr \$ALLOWED_DNS4 udp dport 53 accept' "$LIVE_NFT" \
  "--nextdns must pin DNS at the strong tier"
assert_grep "$NEXTDNS_DNS_LINE" "$RESOLVED_DROP_IN" \
  "--nextdns at the strong tier left resolved unconfigured"
stage_tier strong --dns 192.0.2.53
assert_grep '^DNS=192\.0\.2\.53$' "$RESOLVED_DROP_IN" \
  "--dns at the strong tier left resolved asking a resolver the firewall drops"
ok "a pin named at the strong tier reaches resolved too"

stage_tier lockdown --ipv6 enabled --nextdns abc123
assert_grep '^define ALLOWED_DNS6 = \{ 2a07:a8c0::, 2a07:a8c1:: \}' "$LIVE_NFT" \
  "--nextdns with IPv6 on did not pin NextDNS's IPv6 resolvers"
ok "--nextdns adds NextDNS's IPv6 resolvers when IPv6 is on"

for bad_args in '--nextdns' '--nextdns=' '--nextdns bad.id' '--nextdns abc123 --dns 192.0.2.53' \
    '--dns 192.0.2.53 --next-dns abc123' '--nextdns abc123 --dns-over-tls no'; do
  # shellcheck disable=SC2086 # each case is a list of arguments
  if bash "$PROJECT_ROOT/stages/40-hardening.sh" lockdown $bad_args \
      --yes --allow-unsupported >/dev/null 2>&1; then
    fail "the firewall stage accepted: $bad_args"
  fi
done
ok "a missing or malformed profile ID, or one that conflicts, is refused"

rm -rf "$TKOC_TEST_ROOT"; mkdir -p "$TKOC_TEST_ROOT"
bash "$TKOC" firewall --next-dns=abc123 lockdown --yes --allow-unsupported \
  > "$TEST_AREA/fw-nextdns.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/fw-nextdns.out" >&2; fail "tkoc firewall --next-dns=... failed"; }
assert_grep "$NEXTDNS_DNS_LINE" "$RESOLVED_DROP_IN" "tkoc firewall did not pass --next-dns through"

bash "$TKOC" harden lockdown --nextdns abc123 --dry-run --allow-unsupported \
  > "$TEST_AREA/harden-nextdns.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/harden-nextdns.out" >&2; fail "tkoc harden --nextdns --dry-run failed"; }
assert_grep 'dns: +45\.90\.28\.0#abc123\.dns\.nextdns\.io,45\.90\.30\.0#abc123\.dns\.nextdns\.io \(dns-over-tls yes\)' \
  "$TEST_AREA/harden-nextdns.out" "tkoc harden did not show the NextDNS resolvers it will pin"
if bash "$TKOC" harden lockdown --nextdns abc123 --dns 192.0.2.53 --dry-run --allow-unsupported \
    >/dev/null 2>&1; then
  fail "tkoc harden accepted --nextdns together with --dns"
fi
ok "tkoc firewall and tkoc harden both take --nextdns"

stage_tier strong --ssh-source 192.168.8.0/24
assert_grep '^define SSH_SOURCE = \{ 192\.168\.8\.0/24 \}' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "the SSH source was not rendered"
assert_grep '^\s+ip saddr \$SSH_SOURCE tcp dport 22' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "the SSH carve-out was not rendered"
ok "the SSH carve-out renders with an explicit source"

# A malformed source must be rejected at parse time, before anything is staged.
if bash "$PROJECT_ROOT/stages/40-hardening.sh" strong --ssh-source 'not-an-ip' \
    --yes --allow-unsupported >/dev/null 2>&1; then
  fail "a malformed --ssh-source was accepted"
fi
ok "a malformed --ssh-source is rejected"

# An ambient TKOC_ALLOW_SSH must not open SSH at the lockdown tier.
if TKOC_ALLOW_SSH=enabled bash "$PROJECT_ROOT/stages/40-hardening.sh" lockdown \
    --dns 192.0.2.53 --yes --allow-unsupported >/dev/null 2>&1; then
  fail "an ambient TKOC_ALLOW_SSH opened SSH at the lockdown tier"
fi
ok "an ambient TKOC_ALLOW_SSH is refused at the lockdown tier"

# ── an unreadable /etc/sysconfig/nftables.conf ──────────────────
#
# This is the exact failure that reached a real machine: that file is
# 0600 root:root on Fedora, a plain grep/awk on it as an ordinary user fails
# with "Permission denied", and under `set -e` the run died *after* installing
# the policy and *before* wiring up the boot include or applying anything.

rm -rf "$TKOC_TEST_ROOT"; mkdir -p "$TKOC_TEST_ROOT/etc/sysconfig"
printf 'flush ruleset\ninclude "/etc/nftables/main.nft"\n' \
  > "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf"
chmod 000 "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf"

if [[ -r "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf" ]]; then
  # Running as root (or an fs that ignores modes) makes this case untestable.
  printf 'skip - unreadable-file case needs a non-root user\n'
else
  bash "$PROJECT_ROOT/stages/40-hardening.sh" strong --dry-run --allow-unsupported \
    > "$TEST_AREA/unreadable-dry.out" 2>&1 \
    || { sed 's/^/    /' "$TEST_AREA/unreadable-dry.out" >&2
         fail "a dry run aborted on an unreadable /etc/sysconfig/nftables.conf"; }
  assert_grep 'contents are unknown' "$TEST_AREA/unreadable-dry.out" \
    "the dry run did not say it could not read the file"
  ok "a dry run survives an unreadable /etc/sysconfig/nftables.conf and says so"

  # The real run must reach the end rather than dying half way. It cannot
  # rewrite the file without privilege, so it is expected to fail -- but it
  # must fail *loudly*, marking the snapshot and saying what to do.
  chmod 000 "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf"
  set +e
  bash "$PROJECT_ROOT/stages/40-hardening.sh" strong --yes --allow-unsupported \
    > "$TEST_AREA/unreadable-real.out" 2>&1
  real_rc=$?
  set -e
  if (( real_rc != 0 )); then
    assert_grep 'tkoc state restore' "$TEST_AREA/unreadable-real.out" \
      "a failed run did not tell the user how to roll back"
    ok "a run that cannot finish marks the snapshot and names the rollback command"
  else
    ok "the run completed despite the unreadable file"
  fi
fi
chmod 644 "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf" 2>/dev/null || true

# ── vm net toggles the staged policy ────────────────────────────

stage_tier strong
# Capture to a file rather than piping into `grep -q`. grep -q exits on the
# first match and closes the pipe; with `set -o pipefail` the writer's EPIPE
# then fails the whole pipeline, intermittently, depending on whether it had
# finished writing. That race made this step flap.
vm_state() {
  bash "$PROJECT_ROOT/tools/vm-net.sh" status > "$TEST_AREA/vmnet.out" 2>&1 \
    || { sed 's/^/    /' "$TEST_AREA/vmnet.out" >&2; fail "vm net status failed"; }
  grep -q "passthrough: $1" "$TEST_AREA/vmnet.out" \
    || { sed 's/^/    /' "$TEST_AREA/vmnet.out" >&2; fail "$2"; }
}

vm_state off "guest passthrough should start off"
bash "$PROJECT_ROOT/tools/vm-net.sh" on --yes >/dev/null
vm_state on "vm net on did not restore the rules"
refute_grep '^\s+iifname "virbr\*" counter drop' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "vm net on left the bridge guard active"
assert_grep '^\s+iifname "virbr\*" ct state new.*accept' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "vm net on did not permit new guest connections"
bash "$PROJECT_ROOT/tools/vm-net.sh" off --yes >/dev/null
vm_state off "vm net off did not take effect"
assert_grep '^\s+iifname "virbr\*" counter drop' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "vm net off did not restore the early bridge drop"
refute_grep '^\s+iifname "virbr\*" ct state new.*accept' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" \
  "vm net off left new guest connections accepted"
awk '/iifname "virbr\*" counter drop/ { blocked = NR } /ct state established,related accept/ && blocked && NR > blocked { guarded = 1 } END { exit !guarded }' \
  "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" || fail "vm net off must block guests before established connections"
stage_tier strong
vm_state off "re-applying a firewall tier should return guest passthrough to off"
ok "vm net round-trips the guest passthrough block"

# VirtualBox NAT uses host sockets, so a bridge firewall cannot disconnect it.
# Exercise the CLI integration with a fake VM, including its saved prior state.
mkdir -p "$TEST_AREA/fakebin"
printf 'on\n' > "$TEST_AREA/vbox-cable"
cat > "$TEST_AREA/fakebin/VBoxManage" <<'FAKE_VBOX'
#!/usr/bin/env bash
set -e
case "$1" in
  list) printf '"test" {11111111-1111-1111-1111-111111111111}\n' ;;
  showvminfo)
    printf 'VMState="%s"\nnic1="nat"\ncableconnected1="%s"\n' "${FAKE_VBOX_STATE:-poweroff}" "$(cat "$FAKE_VBOX_CABLE")"
    ;;
  getextradata)
    if [[ -f "$FAKE_VBOX_RESTORE" ]]; then printf 'Value: on\n'; else printf 'No value set!\n'; fi
    ;;
  setextradata)
    if [[ "${4:-}" == on ]]; then printf 'on\n' > "$FAKE_VBOX_RESTORE"; else rm -f "$FAKE_VBOX_RESTORE"; fi
    ;;
  modifyvm)
    case "$3" in
      --cable-connected*) printf '%s\n' "$4" > "$FAKE_VBOX_CABLE" ;;
      *) printf '%s\n' "${@:3}" >> "$FAKE_VBOX_MODIFY" ;;
    esac
    ;;
  *) exit 1 ;;
esac
FAKE_VBOX
chmod +x "$TEST_AREA/fakebin/VBoxManage"
export FAKE_VBOX_CABLE="$TEST_AREA/vbox-cable"
export FAKE_VBOX_RESTORE="$TEST_AREA/vbox-restore"
export FAKE_VBOX_MODIFY="$TEST_AREA/vbox-modify"
export TKOC_TEST_VBOX=enabled
export PATH="$TEST_AREA/fakebin:$PATH"
bash "$PROJECT_ROOT/tools/vm-net.sh" off --yes >/dev/null
[[ "$(cat "$FAKE_VBOX_CABLE")" == off && -f "$FAKE_VBOX_RESTORE" ]] \
  || fail "vm net off did not disconnect and remember the VirtualBox adapter"
bash "$PROJECT_ROOT/tools/vm-net.sh" on --yes >/dev/null
[[ "$(cat "$FAKE_VBOX_CABLE")" == on && ! -f "$FAKE_VBOX_RESTORE" ]] \
  || fail "vm net on did not restore the VirtualBox adapter"
assert_grep '^--nat-bind-ip1=10\.254\.254\.1$' "$FAKE_VBOX_MODIFY" \
  "vm net on did not bind the NAT adapter to the policy's VM source address"
assert_grep '^--nat-dns-host-resolver1=on$' "$FAKE_VBOX_MODIFY" \
  "vm net on bound the NAT adapter without moving its DNS to the host resolver"
assert_grep '^DNSStubListenerExtra=10\.254\.254\.1$' "$TKOC_TEST_ROOT/etc/systemd/resolved.conf.d/91-tkoc-vm-dns.conf" \
  "vm net on did not give resolved a listener for guest DNS"
ok "vm net controls VirtualBox NAT adapters and binds them off the LAN"

# A running VM cannot be rebound, so a cable tkoc took out must stay out.
bash "$PROJECT_ROOT/tools/vm-net.sh" off --yes >/dev/null
FAKE_VBOX_STATE=running bash "$PROJECT_ROOT/tools/vm-net.sh" on --yes > "$TEST_AREA/vbox-running.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/vbox-running.out" >&2; fail "vm net on failed with a running VM"; }
[[ "$(cat "$FAKE_VBOX_CABLE")" == off ]] \
  || fail "vm net on reconnected a running VM it could not bind"
assert_grep 'cannot be bound now' "$TEST_AREA/vbox-running.out" \
  "vm net on did not say why the running VM stayed disconnected"
bash "$PROJECT_ROOT/tools/vm-net.sh" on --yes >/dev/null
[[ "$(cat "$FAKE_VBOX_CABLE")" == on ]] || fail "vm net on did not reconnect the VM once it was off"
unset TKOC_TEST_VBOX FAKE_VBOX_CABLE FAKE_VBOX_RESTORE FAKE_VBOX_MODIFY
ok "a running VM that cannot be bound is left disconnected"

# ── tkoc lab: a malware lab behind a gateway ────────────────────
#
# A fake VirtualBox with two VMs, kept as files: "gw" becomes the gateway and
# "victim" a lab member. vm-net runs against the same fake, to show that
# `tkoc vm on` never plugs the lab's uplink back in.
LAB_BIN="$TEST_AREA/lab-bin"
export FAKE_LAB="$TEST_AREA/fake-lab"
mkdir -p "$LAB_BIN" "$FAKE_LAB/vms" "$FAKE_LAB/extra" "$FAKE_LAB/snaps"
cat > "$LAB_BIN/VBoxManage" <<'FAKE_LAB_VBOX'
#!/usr/bin/env bash
set -euo pipefail
d="$FAKE_LAB"
printf '%s\n' "$*" >> "$d/log"
vm_file() {
  local f
  [[ -f "$d/vms/$1" ]] && { printf '%s' "$d/vms/$1"; return 0; }
  for f in "$d"/vms/*; do grep -qxF "name=\"$1\"" "$f" && { printf '%s' "$f"; return 0; }; done
  return 1
}
set_key() {
  if grep -q "^$2=" "$1"; then sed -i "s|^$2=.*|$2=\"$3\"|" "$1"; else printf '%s="%s"\n' "$2" "$3" >> "$1"; fi
}
case "$1" in
  list)
    for f in "$d"/vms/*; do
      printf '"%s" {%s}\n' "$(sed -n 's/^name="\(.*\)"$/\1/p' "$f")" "$(basename -- "$f")"
    done ;;
  showvminfo) f="$(vm_file "$2")" || exit 1; cat "$f" ;;
  getextradata)
    f="$(vm_file "$2")" || exit 1; k="$(basename -- "$f")_${3//\//_}"
    if [[ -f "$d/extra/$k" ]]; then printf 'Value: %s\n' "$(cat "$d/extra/$k")"; else printf 'No value set!\n'; fi ;;
  setextradata)
    f="$(vm_file "$2")" || exit 1; k="$(basename -- "$f")_${3//\//_}"
    if [[ -n "${4:-}" ]]; then printf '%s' "$4" > "$d/extra/$k"; else rm -f "$d/extra/$k"; fi ;;
  modifyvm)
    f="$(vm_file "$2")" || exit 1
    # Both spellings: --opt=value and --opt value.
    args=() pending=""
    for a in "${@:3}"; do
      if [[ -n "$pending" ]]; then args+=("$pending=$a"); pending=""
      elif [[ "$a" == --*=* ]]; then args+=("$a")
      else pending="$a"; fi
    done
    for a in "${args[@]}"; do
      k="${a%%=*}"; k="${k#--}"; v="${a#*=}"
      case "$k" in
        nic[0-9]*|intnet[0-9]*) set_key "$f" "$k" "$v" ;;
        cable-connected*) set_key "$f" "cableconnected${k#cable-connected}" "$v" ;;
        clipboard-mode) set_key "$f" clipboard "$v" ;;
        drag-and-drop) set_key "$f" draganddrop "$v" ;;
        bridge-adapter*) set_key "$f" "bridgeadapter${k#bridge-adapter}" "$v" ;;
        host-only-adapter*) set_key "$f" "hostonlyadapter${k#host-only-adapter}" "$v" ;;
        nat-bind-ip*)
          cfg="$(sed -n 's/^CfgFile="\(.*\)"$/\1/p' "$f")"
          printf '<?xml version="1.0"?>\n<VirtualBox xmlns="http://www.virtualbox.org/"><Machine><Hardware><Network><Adapter slot="%s"><NAT hostip="%s"/></Adapter></Network></Hardware></Machine></VirtualBox>\n' \
            "$(( ${k#nat-bind-ip} - 1 ))" "$v" > "$cfg" ;;
      esac
    done ;;
  controlvm)
    f="$(vm_file "$2")" || exit 1
    case "$3" in
      setlinkstate*) set_key "$f" "cableconnected${3#setlinkstate}" "$4" ;;
      poweroff) set_key "$f" VMState poweroff ;;
      *) exit 1 ;;
    esac ;;
  snapshot)
    f="$(vm_file "$2")" || exit 1; s="$d/snaps/$(basename -- "$f")"
    case "$3" in
      take) printf '%s\n' "$4" >> "$s" ;;
      delete) { grep -vxF "$4" "$s" || true; } > "$s.new"; mv "$s.new" "$s" ;;
      restore) grep -qxF "$4" "$s" || exit 1; printf '%s\n' "$4" > "$d/restored-$(basename -- "$f")" ;;
      list)
        [[ -s "$s" ]] || { printf 'This machine does not have any snapshots\n'; exit 1; }
        i=0
        while IFS= read -r n; do
          if (( i == 0 )); then printf 'SnapshotName="%s"\n' "$n"; else printf 'SnapshotName-%s="%s"\n' "$i" "$n"; fi
          i=$((i + 1))
        done < "$s" ;;
      *) exit 1 ;;
    esac ;;
  sharedfolder) f="$(vm_file "$3")" || exit 1; sed -i "/^SharedFolderNameMachineMapping[0-9]*=\"${4#--name=}\"$/d" "$f" ;;
  storageattach) vm_file "$2" >/dev/null || exit 1 ;;
  *) exit 1 ;;
esac
FAKE_LAB_VBOX
cat > "$LAB_BIN/genisoimage" <<'FAKE_ISO'
#!/usr/bin/env bash
out="" dir=""
while (( $# > 0 )); do
  case "$1" in -o|-V) [[ "$1" == -o ]] && out="$2"; shift 2 ;; -*) shift ;; *) dir="$1"; shift ;; esac
done
cp -- "$dir/lab.env" "$FAKE_LAB/iso-lab.env"
cmp -s -- "$dir/lab-gateway.sh" "$FAKE_LAB_GATEWAY_SCRIPT" || exit 1
: > "$out"
FAKE_ISO
chmod +x "$LAB_BIN/VBoxManage" "$LAB_BIN/genisoimage"
export FAKE_LAB_GATEWAY_SCRIPT="$PROJECT_ROOT/config/lab/lab-gateway.sh"
cat > "$FAKE_LAB/vms/22222222-2222-2222-2222-222222222222" <<EOF
name="gw"
UUID="22222222-2222-2222-2222-222222222222"
CfgFile="$FAKE_LAB/gw.vbox"
VMState="poweroff"
storagecontrollername0="IDE"
storagecontrollertype0="PIIX4"
"IDE-0-0"="emptydrive"
nic1="nat"
natnet1="nat"
cableconnected1="on"
macaddress1="0800270000AA"
nic2="none"
macaddress2="0800270000BB"
nic3="bridged"
bridgeadapter3="enp42s0"
cableconnected3="on"
nic4="none"
clipboard="bidirectional"
draganddrop="bidirectional"
EOF
cat > "$FAKE_LAB/vms/33333333-3333-3333-3333-333333333333" <<EOF
name="victim"
UUID="33333333-3333-3333-3333-333333333333"
CfgFile="$FAKE_LAB/victim.vbox"
VMState="poweroff"
nic1="nat"
natnet1="nat"
cableconnected1="on"
nic2="hostonly"
hostonlyadapter2="vboxnet0"
cableconnected2="off"
clipboard="bidirectional"
draganddrop="bidirectional"
SharedFolderNameMachineMapping1="loot"
SharedFolderPathMachineMapping1="/home/me/loot"
EOF
lab() { PATH="$LAB_BIN:$PATH" TKOC_TEST_VBOX=enabled bash "$PROJECT_ROOT/tools/lab.sh" "$@"; }
lab_field() { sed -n "s/^$2=\"\(.*\)\"$/\1/p" "$FAKE_LAB/vms/$1"; }
GW=22222222-2222-2222-2222-222222222222
VICTIM=33333333-3333-3333-3333-333333333333
extra() { cat "$FAKE_LAB/extra/${1}_${2//\//_}" 2>/dev/null || true; }

TKOC_TEST_VBOX='' bash "$PROJECT_ROOT/tools/lab.sh" status > "$TEST_AREA/lab-guard.out" 2>&1 \
  && fail "tkoc lab touched VirtualBox under the test root without a fake"
assert_grep 'test root' "$TEST_AREA/lab-guard.out" "tkoc lab did not say why it refused under the test root"

lab gateway gw --yes > "$TEST_AREA/lab-gw.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/lab-gw.out" >&2; fail "tkoc lab gateway failed"; }
[[ "$(lab_field "$GW" nic1)" == nat && "$(lab_field "$GW" cableconnected1)" == off ]] \
  || fail "lab gateway left the uplink plugged in"
grep -q 'hostip="10.254.254.1"' "$FAKE_LAB/gw.vbox" || fail "lab gateway did not bind the uplink off the LAN"
[[ "$(lab_field "$GW" nic2)" == intnet && "$(lab_field "$GW" intnet2)" == tkoc-lab ]] \
  || fail "lab gateway did not put nic 2 on the lab network"
[[ "$(lab_field "$GW" nic3)" == none ]] || fail "lab gateway kept a bridged adapter"
[[ "$(lab_field "$GW" clipboard)" == disabled && "$(lab_field "$GW" draganddrop)" == disabled ]] \
  || fail "lab gateway left the clipboard or drag-and-drop on"
[[ "$(extra "$GW" tkoc/lab/role)" == gateway ]] || fail "lab gateway did not record the role"
[[ "$(extra "$GW" tkoc/lab/saved-nics)" == '1=nat,on;3=bridged:enp42s0,on;' ]] \
  || fail "lab gateway did not record the adapters it replaced: $(extra "$GW" tkoc/lab/saved-nics)"
assert_grep '^LAB_MAC=08:00:27:00:00:bb$' "$FAKE_LAB/iso-lab.env" "the setup disc names the wrong lab adapter"
assert_grep '^UPLINK_MAC=08:00:27:00:00:aa$' "$FAKE_LAB/iso-lab.env" "the setup disc names the wrong uplink"
assert_grep '^UPLINK_DNS=10\.0\.2\.3$' "$FAKE_LAB/iso-lab.env" "the setup disc has the wrong uplink DNS"
assert_grep '^storageattach 2{8}-.* --storagectl=IDE --port=0 --device=0 --type=dvddrive' "$FAKE_LAB/log" \
  "lab gateway did not put the setup disc in the gateway's empty drive"
lab gateway gw --yes >/dev/null 2>&1 || fail "re-running lab gateway failed"
[[ "$(extra "$GW" tkoc/lab/saved-nics)" == '1=nat,on;3=bridged:enp42s0,on;' ]] \
  || fail "re-running lab gateway overwrote the adapters it first recorded"
ok "tkoc lab gateway: uplink bound and unplugged, lab adapter, host channels off, setup disc"

# The rules the gateway loads, rendered from the disc's settings.
gw_rules() { TKOC_LAB_IF=lab0 TKOC_LAB_UPLINK_IF=up0 bash "$PROJECT_ROOT/config/lab/lab-gateway.sh" rules "$1" "$FAKE_LAB/iso-lab.env"; }
gw_rules sealed > "$TEST_AREA/rules-sealed"
gw_rules fake > "$TEST_AREA/rules-fake"
gw_rules real > "$TEST_AREA/rules-real"
refute_grep 'ACCEPT|REDIRECT|DNAT|MASQUERADE' "$TEST_AREA/rules-sealed" "the sealed gateway answers or forwards something"
assert_grep '^-A TKOC-LAB-IN -i lab0 -j DROP$' "$TEST_AREA/rules-sealed" "the sealed gateway does not drop the lab"
assert_grep '^-A TKOC-LAB-PRE -i lab0 -p tcp -j REDIRECT' "$TEST_AREA/rules-fake" "fake mode does not catch every TCP port"
assert_grep '^-A TKOC-LAB-PRE -i lab0 -p udp -j REDIRECT' "$TEST_AREA/rules-fake" "fake mode does not catch every UDP port"
refute_grep 'FWD.*ACCEPT|MASQUERADE' "$TEST_AREA/rules-fake" "fake mode forwards lab traffic"
assert_grep '^-A TKOC-LAB-POST -s 10\.66\.0\.1/24 -o up0 -j MASQUERADE$' "$TEST_AREA/rules-real" "real mode does not masquerade"
assert_grep '^-A TKOC-LAB-PRE -i lab0 -p udp --dport 53 -j DNAT --to-destination 10\.0\.2\.3$' "$TEST_AREA/rules-real" \
  "real mode does not send lab DNS to the uplink's resolver"
private="$(grep -n 'FWD -i lab0 -d 0\.0\.0\.0/8,10\.0\.0\.0/8.*192\.168\.0\.0/16.* -j DROP$' "$TEST_AREA/rules-real" | cut -d: -f1)"
open="$(grep -n '^-A TKOC-LAB-FWD -i lab0 -o up0 -j ACCEPT$' "$TEST_AREA/rules-real" | cut -d: -f1)"
[[ -n "$private" && -n "$open" ]] && (( private < open )) || fail "real mode forwards the lab before refusing private ranges"
ok "the gateway's rules: sealed answers nothing, fake forwards nothing, real refuses private ranges"

lab add victim --yes > "$TEST_AREA/lab-add.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/lab-add.out" >&2; fail "tkoc lab add failed"; }
[[ "$(lab_field "$VICTIM" nic1)" == intnet && "$(lab_field "$VICTIM" intnet1)" == tkoc-lab \
   && "$(lab_field "$VICTIM" cableconnected1)" == on ]] || fail "lab add did not put the VM on the lab network"
[[ "$(lab_field "$VICTIM" nic2)" == none ]] || fail "lab add left a second adapter"
[[ "$(lab_field "$VICTIM" clipboard)" == disabled ]] || fail "lab add left the clipboard on"
grep -q '^SharedFolderNameMachineMapping' "$FAKE_LAB/vms/$VICTIM" && fail "lab add left a shared folder"
grep -qxF tkoc-lab-clean "$FAKE_LAB/snaps/$VICTIM" || fail "lab add took no clean snapshot"
lab add gw --yes >/dev/null 2>&1 && fail "lab add accepted the gateway as a member"
lab gateway victim --yes >/dev/null 2>&1 && fail "lab gateway accepted a lab member"
ok "tkoc lab add: one lab adapter, host channels off, clean snapshot"

lab uplink on < /dev/null >/dev/null 2>&1 && fail "lab uplink on did not ask first"
[[ "$(lab_field "$GW" cableconnected1)" == off ]] || fail "lab uplink on plugged in without asking"
lab uplink on --yes >/dev/null 2>&1 || fail "lab uplink on --yes failed"
[[ "$(lab_field "$GW" cableconnected1)" == on ]] || fail "lab uplink on did not plug the uplink in"
# A `tkoc vm off` and `on` later, the uplink must still be out.
PATH="$LAB_BIN:$PATH" TKOC_TEST_VBOX=enabled bash "$PROJECT_ROOT/tools/vm-net.sh" off --yes >/dev/null
PATH="$LAB_BIN:$PATH" TKOC_TEST_VBOX=enabled bash "$PROJECT_ROOT/tools/vm-net.sh" on --yes > "$TEST_AREA/lab-vmon.out" 2>&1
[[ "$(lab_field "$GW" cableconnected1)" == off ]] || fail "tkoc vm on plugged the lab uplink back in"
assert_grep 'lab uplink left unplugged' "$TEST_AREA/lab-vmon.out" "tkoc vm on did not say it left the lab uplink out"
[[ "$(lab_field "$GW" cableconnected2)" == on && "$(lab_field "$VICTIM" cableconnected1)" == on ]] \
  || fail "tkoc vm on did not reconnect the lab network"
lab uplink on --yes >/dev/null 2>&1 && lab uplink off >/dev/null 2>&1
[[ "$(lab_field "$GW" cableconnected1)" == off ]] || fail "lab uplink off did not unplug the uplink"
ok "the lab uplink is plugged in only by tkoc lab uplink on, never by tkoc vm on"

sed -i 's/^VMState=.*/VMState="running"/' "$FAKE_LAB/vms/$VICTIM"
lab revert victim --yes >/dev/null 2>&1 || fail "lab revert failed"
[[ "$(lab_field "$VICTIM" VMState)" == poweroff && -f "$FAKE_LAB/restored-$VICTIM" ]] \
  || fail "lab revert did not power off and restore the clean snapshot"
lab status > "$TEST_AREA/lab-status.out" 2>&1 || fail "lab status failed"
assert_grep 'gateway: +gw' "$TEST_AREA/lab-status.out" "lab status does not show the gateway"
assert_grep 'member: +victim' "$TEST_AREA/lab-status.out" "lab status does not show the member"
assert_grep 'unplugged -- fake internet' "$TEST_AREA/lab-status.out" "lab status does not show the uplink state"
lab remove victim --dry-run --yes >/dev/null 2>&1 || fail "lab remove --dry-run failed"
[[ "$(lab_field "$VICTIM" nic1)" == intnet ]] || fail "lab remove --dry-run changed the VM"
lab remove victim --yes >/dev/null 2>&1 || fail "lab remove failed"
[[ "$(lab_field "$VICTIM" nic1)" == nat && "$(lab_field "$VICTIM" nic2)" == hostonly \
   && "$(lab_field "$VICTIM" hostonlyadapter2)" == vboxnet0 && "$(lab_field "$VICTIM" cableconnected2)" == off ]] \
  || fail "lab remove did not put the previous adapters back"
grep -q 'hostip="10.254.254.1"' "$FAKE_LAB/victim.vbox" || fail "lab remove restored NAT without binding it off the LAN"
[[ -z "$(extra "$VICTIM" tkoc/lab/role)" && "$(lab_field "$VICTIM" clipboard)" == disabled ]] \
  || fail "lab remove kept the role, or turned host channels back on"
unset FAKE_LAB FAKE_LAB_GATEWAY_SCRIPT
ok "tkoc lab revert, status and remove"

# `tkoc vm on|off` drives both halves; `vm net` alone must leave the host alone.
VM_BLOCK="$TKOC_TEST_ROOT/etc/modprobe.d/tkoc-vm-block.conf"
bash "$TKOC" vm net off --yes >/dev/null
[[ -e "$VM_BLOCK" ]] && fail "tkoc vm net off touched the host module block"
bash "$TKOC" vm off --yes >/dev/null
vm_state off "tkoc vm off did not cut guest networking"
assert_grep '^install kvm /bin/false$' "$VM_BLOCK" "tkoc vm off did not block the KVM module"
assert_grep '^install vboxdrv /bin/false$' "$VM_BLOCK" "tkoc vm off did not block the VirtualBox driver"
bash "$TKOC" vm status > "$TEST_AREA/vm-status.out" 2>&1
assert_grep 'passthrough: off' "$TEST_AREA/vm-status.out" "tkoc vm status left out the network half"
assert_grep 'host VM services and modules: off' "$TEST_AREA/vm-status.out" "tkoc vm status left out the host half"
bash "$TKOC" vm on --yes >/dev/null
vm_state on "tkoc vm on did not restore guest networking"
[[ -e "$VM_BLOCK" ]] && fail "tkoc vm on left the module block in place"
ok "tkoc vm on|off switches guest networking and the host's VM modules together"

# ── odysseus opens its own bridges, and nothing else ────────────

# Just enough of docker for tools/odysseus.sh. The stack is "none" until
# compose creates it, which is also when its network (and so its bridge)
# appears. Starting it records whether that bridge was already allowed.
cat > "$TEST_AREA/fakebin/docker" <<'FAKE_DOCKER'
#!/usr/bin/env bash
set -e
state="$(cat "$FAKE_DOCKER_STATE" 2>/dev/null || printf none)"
printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
net_id=0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
case "$1 ${2:-}" in
  "info "*) printf '29.0.0\n' ;;
  "ps "*) ;;
  "compose version") printf 'Docker Compose version v5.0.0\n' ;;
  "compose config") printf 'name: odysseus\nservices:\n  odysseus:\n' ;;
  "compose up")
    if [[ " $* " == *" --no-start "* ]]; then
      [[ "$state" != none ]] || printf 'created\n' > "$FAKE_DOCKER_STATE"
    else
      if grep -qE '^\s+iifname \{[^}]*"br-0123456789ab"' "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft"; then
        printf 'allowed\n' > "$FAKE_DOCKER_STATE.at-start"
      else
        printf 'blocked\n' > "$FAKE_DOCKER_STATE.at-start"
      fi
      printf 'running\n' > "$FAKE_DOCKER_STATE"
    fi ;;
  "compose stop") [[ "$state" == none ]] || printf 'stopped\n' > "$FAKE_DOCKER_STATE" ;;
  "compose ps")
    case "$state" in
      running) printf 'odysseus running Up 2 seconds\nsearxng running Up 9 seconds (healthy)\n' ;;
      created|stopped) printf 'odysseus exited Exited (0)\nsearxng exited Exited (0)\n' ;;
    esac ;;
  "compose port") [[ "$state" == running ]] && printf '127.0.0.1:7011\n' ;;
  "network ls") [[ "$state" == none ]] || printf '%s\n' "$net_id" ;;
  "network inspect")
    if [[ "${*: -1}" == bridge ]]; then printf 'bridge-id docker0\n'; else printf '%s \n' "$net_id"; fi ;;
  *) exit 1 ;;
esac
FAKE_DOCKER
chmod +x "$TEST_AREA/fakebin/docker"
# llamakit reports the llama-servers it runs for containers, one port a line.
printf '#!/usr/bin/env bash\n[[ "$1" == ports ]] && printf "8081\\n"\n' > "$TEST_AREA/fakebin/llamakit"
chmod +x "$TEST_AREA/fakebin/llamakit"
export TKOC_LLAMAKIT="$TEST_AREA/fakebin/llamakit"
ODY="$TEST_AREA/odysseus"
mkdir -p "$ODY"
printf 'services:\n  odysseus:\n    image: example\n' > "$ODY/docker-compose.yml"
export TKOC_TEST_DOCKER=enabled
export FAKE_DOCKER_STATE="$TEST_AREA/docker-state" FAKE_DOCKER_LOG="$TEST_AREA/docker.log"
NFT="$TKOC_TEST_ROOT/etc/nftables/tkoc.nft"
ODY_RULE='^\s+iifname \{ "docker0", "br-0123456789ab" \} counter name forward_odysseus accept$'
ODY_HOST_RULE='^\s+iifname \{ "docker0", "br-0123456789ab" \} tcp dport \{ 8081, 11434 \} counter accept$'

# The line number of the first match of an extended regex in the policy.
nft_line() { grep -nE "$1" "$NFT" | head -1 | cut -d: -f1; }

ody_state() {
  bash "$TKOC" odysseus status --dir "$ODY" > "$TEST_AREA/ody.out" 2>&1 \
    || { sed 's/^/    /' "$TEST_AREA/ody.out" >&2; fail "odysseus status failed"; }
  grep -q "Odysseus network: $1" "$TEST_AREA/ody.out" \
    || { sed 's/^/    /' "$TEST_AREA/ody.out" >&2; fail "$2"; }
}

stage_tier strong
ody_state off "the Odysseus network should start off"
refute_grep '^\s+(iifname|oifname) \{' "$NFT" "a fresh tier must leave the Odysseus block inert"

bash "$TKOC" odysseus on --dir "$ODY" > "$TEST_AREA/ody-on.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/ody-on.out" >&2; fail "odysseus on failed"; }
ody_state on "odysseus on did not open the Odysseus network"
assert_grep "$ODY_RULE" "$NFT" "odysseus on did not allow docker0 and the compose bridge out"
assert_grep '^\s+oifname \{ "docker0", "br-0123456789ab" \} ct state established,related accept$' "$NFT" \
  "odysseus on did not let replies back to the containers"
assert_grep '^\s+iifname "docker\*" counter drop' "$NFT" "odysseus on must leave the guard for other Docker bridges"
assert_grep '^\s+iifname "virbr\*" counter drop' "$NFT" "odysseus on must leave VM bridges blocked"
refute_grep '^\s+oifname \{[^}]*\} (counter name forward_odysseus )?accept$' "$NFT" \
  "odysseus on must not accept new connections into the containers"
ody_open="$(grep -nE "$ODY_RULE" "$NFT" | cut -d: -f1)"
ody_guard="$(grep -nE '^\s+iifname "docker\*" counter drop' "$NFT" | cut -d: -f1)"
(( ody_open < ody_guard )) || fail "the Odysseus accept must come before the guard that drops Docker bridges"
[[ "$(cat "$FAKE_DOCKER_STATE")" == running ]] || fail "odysseus on did not start the stack"
[[ "$(cat "$FAKE_DOCKER_STATE.at-start")" == allowed ]] \
  || fail "odysseus on started the stack before its new bridge was allowed"
assert_grep "$ODY_HOST_RULE" "$NFT" "odysseus on did not let the bridges call Ollama and llamakit's port on this host"
ody_host="$(nft_line "$ODY_HOST_RULE")"
(( $(nft_line '^\s+chain input') < ody_host && ody_host < $(nft_line 'log prefix "tkoc input drop: "') )) \
  || fail "the model-port accept must sit in the input chain, above its final drop"
(( ody_host < $(nft_line '^\s+chain forward') )) || fail "the model-port accept must not be in the forward chain"
assert_grep 'model servers on this host: reachable on TCP 8081, 11434' "$TEST_AREA/ody.out" \
  "odysseus status did not show the model ports"
assert_grep 'Odysseus is ON' "$TEST_AREA/ody-on.out" "odysseus on did not report its result"
assert_grep 'http://127.0.0.1:7011' "$TEST_AREA/ody-on.out" "odysseus on did not say where to open it"
vm_state off "odysseus on must not turn on guest passthrough for every VM"

bash "$TKOC" odysseus off --dir "$ODY" > "$TEST_AREA/ody-off.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/ody-off.out" >&2; fail "odysseus off failed"; }
ody_state off "odysseus off did not close the Odysseus network"
refute_grep '^\s+(iifname|oifname) \{' "$NFT" "odysseus off left an Odysseus rule live"
[[ "$(cat "$FAKE_DOCKER_STATE")" == stopped ]] || fail "odysseus off did not stop the stack"
assert_grep 'Odysseus is OFF' "$TEST_AREA/ody-off.out" "odysseus off did not report its result"
assert_grep '^# TKOC_ODYSSEUS_OFF: +iifname \{ "docker0", "br-0123456789ab" \} tcp dport \{ 8081, 11434 \} counter accept$' \
  "$NFT" "odysseus off did not leave the model-port rule inert"
assert_grep 'model servers on this host: not reachable' "$TEST_AREA/ody.out" "odysseus status still showed the model ports open"

bash "$TKOC" odysseus net on --dir "$ODY" --models 9000,11434 >/dev/null
assert_grep '^\s+iifname \{[^}]*\} tcp dport \{ 9000, 11434 \} counter accept$' "$NFT" "--models did not choose the ports"
bash "$TKOC" odysseus net off --dir "$ODY" >/dev/null
if bash "$TKOC" odysseus net on --dir "$ODY" --models 80,nope >/dev/null 2>&1; then
  fail "--models accepted something that is not a port"
fi
if bash "$TKOC" odysseus off --dir "$ODY" --models 9000 >/dev/null 2>&1; then
  fail "--models was accepted with off"
fi
refute_grep '^\s+iifname \{[^}]*\} tcp dport' "$NFT" "a rejected --models left a model-port rule live"

bash "$TKOC" odysseus net on --dir "$ODY" >/dev/null
ody_state on "odysseus net on did not open the Odysseus network"
[[ "$(cat "$FAKE_DOCKER_STATE")" == stopped ]] || fail "odysseus net on must not start the stack"
TKOC_ODYSSEUS_DIR="$ODY" bash "$TKOC" odysseus status > "$TEST_AREA/ody-env.out" 2>&1
assert_grep "checkout: $ODY" "$TEST_AREA/ody-env.out" "TKOC_ODYSSEUS_DIR did not choose the checkout"
stage_tier strong
ody_state off "re-applying a firewall tier should close the Odysseus network"
ok "tkoc odysseus on|off opens and closes only the Odysseus bridges and their model ports, and starts and stops the stack"

# A policy installed before the model-port block existed gets it, in the input
# chain above the drop, the first time the network half changes.
sed -i '/^        # TKOC_ODYSSEUS_HOST_BEGIN$/,/^        # TKOC_ODYSSEUS_HOST_END$/d' "$NFT"
refute_grep '^\s+# TKOC_ODYSSEUS_HOST_(BEGIN|END)$' "$NFT" "could not stage a policy without the model-port block"
assert_grep 'table inet tkoc_host' "$NFT" "staging a policy without the model-port block damaged the rest of it"
ody_state off "status must still read a policy without the model-port block"
bash "$TKOC" odysseus net on --dir "$ODY" > "$TEST_AREA/ody-migrate.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/ody-migrate.out" >&2; fail "odysseus net on failed on a policy without the model-port block"; }
[[ "$(grep -c '^        # TKOC_ODYSSEUS_HOST_BEGIN$' "$NFT")" == 1 ]] || fail "the model-port block was not added exactly once"
assert_grep "$ODY_HOST_RULE" "$NFT" "the added model-port block did not go live"
ody_host="$(nft_line "$ODY_HOST_RULE")"
(( $(nft_line '^\s+chain input') < ody_host && ody_host < $(nft_line 'log prefix "tkoc input drop: "') )) \
  || fail "the added model-port block landed outside the input chain's accept area"
bash "$TKOC" odysseus net off --dir "$ODY" >/dev/null
refute_grep '^\s+(iifname|oifname) \{' "$NFT" "odysseus off left a rule live after the policy was upgraded"
unset TKOC_TEST_DOCKER FAKE_DOCKER_STATE FAKE_DOCKER_LOG TKOC_LLAMAKIT
ok "tkoc odysseus adds the model-port block to a policy that predates it"

# ── tkoc llama makes a server folder from a local model ────────

# A real (tiny) GGUF: just the header and the metadata llamakit reads.
LLAMA_MODELS="$TEST_AREA/models"
TINY="$LLAMA_MODELS/lmstudio/someone/Tiny-Model-GGUF/Tiny-Model-1B-Q4_K_M.gguf"
mkdir -p "$(dirname "$TINY")"
python3 - "$TINY" <<'MAKE_GGUF'
import struct, sys
def text(s):
    b = s.encode(); return struct.pack("<Q", len(b)) + b
meta = [("general.architecture", 8, "llama"), ("general.size_label", 8, "1B"),
        ("llama.context_length", 4, 8192), ("general.file_type", 4, 15),
        ("tokenizer.chat_template", 8, "{% for m in messages %}{{ m.content }}{% endfor %}")]
out = b"GGUF" + struct.pack("<IQQ", 3, 0, len(meta))
for key, kind, value in meta:
    out += text(key) + struct.pack("<I", kind) + (text(value) if kind == 8 else struct.pack("<I", value))
open(sys.argv[1], "wb").write(out)
MAKE_GGUF
# A llama-server that "sees" a GPU and knows the flags serve.py asks about.
cat > "$TEST_AREA/fakebin/llama-server-fake" <<'FAKE_SERVER'
#!/usr/bin/env bash
case "$1" in
  --list-devices) printf 'Available devices:\n  FAKE0: Test GPU (1000 MiB, 1000 MiB free)\n' ;;
  --help) printf -- '--chat-template-file --chat-template-kwargs --sleep-idle-seconds --webui-config\n'
          printf -- '--mcp-servers-json --allow-unauthenticated-tools\n' ;;
esac
FAKE_SERVER
chmod +x "$TEST_AREA/fakebin/llama-server-fake"
export LLAMAKIT_MODELS="$LLAMA_MODELS" LLAMA_SERVER="$TEST_AREA/fakebin/llama-server-fake"
SERVER="$LLAMA_MODELS/servers/testbot"

bash "$TKOC" llama --help > "$TEST_AREA/llama-help.out" 2>&1 || fail "tkoc llama --help failed"
assert_grep 'usage: tkoc llama' "$TEST_AREA/llama-help.out" "tkoc llama --help did not name itself"
bash "$TKOC" llama new tiny --name Testbot --persona "You are Testbot." > "$TEST_AREA/llama-new.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/llama-new.out" >&2; fail "tkoc llama new failed"; }
for f in config.json persona.md chat-template.jinja serve.py websearch.py llama-testbot.service README.md; do
  assert_file "$SERVER/$f"
done
[[ -x "$SERVER/serve.py" ]] || fail "the server's serve.py is not executable"
[[ -x "$SERVER/websearch.py" ]] || fail "the server's websearch.py is not executable"
assert_grep '^You are Testbot\.$' "$SERVER/persona.md" "--persona did not become persona.md"
assert_grep 'llamakit_persona' "$SERVER/chat-template.jinja" "the chat template does not apply persona.md"
assert_grep '"ctx_size": 8192,' "$SERVER/config.json" "the context was not read from the model (8192)"
assert_grep '"quantization": "Q4_K_M"' "$SERVER/config.json" "the quantization was not read from the file name"
assert_grep '"host": "127.0.0.1"' "$SERVER/config.json" "a new server must listen on this computer only"
assert_grep '"web_search": true' "$SERVER/config.json" "a new server should have web search on"
"$SERVER/serve.py" --dry-run > "$TEST_AREA/llama-dry.out" 2>/dev/null || fail "serve.py --dry-run failed"
assert_grep 'mcp-servers-json .*websearch\.py' "$TEST_AREA/llama-dry.out" "serve.py did not hand llama-server websearch.py"
refute_grep 'allow-unauthenticated-tools' "$TEST_AREA/llama-dry.out" \
  "a server on 127.0.0.1 must not need --allow-unauthenticated-tools"
assert_grep 'tkoc llama serve testbot' "$SERVER/README.md" "the server's README does not use tkoc llama"
assert_grep 'FAKE0: Test GPU' "$TEST_AREA/llama-new.out" "tkoc llama new did not say which llama-server it found"
[[ -z "$(bash "$TKOC" llama ports)" ]] || fail "a local-only server must not be listed by tkoc llama ports"
bash "$TKOC" llama list > "$TEST_AREA/llama-list.out" 2>&1 || fail "tkoc llama list failed"
assert_grep 'Tiny-Model-1B-Q4_K_M\.gguf' "$TEST_AREA/llama-list.out" "tkoc llama list did not find the model file"
assert_grep '^  testbot ' "$TEST_AREA/llama-list.out" "tkoc llama list did not show the server"

printf 'Changed by hand.\n' > "$SERVER/persona.md"
if bash "$TKOC" llama new tiny --name Testbot >/dev/null 2>&1; then
  fail "tkoc llama new overwrote an existing server without --force"
fi
bash "$TKOC" llama new tiny -o "$SERVER" --force >/dev/null 2>&1 || fail "tkoc llama new --force failed"
assert_grep '^Changed by hand\.$' "$SERVER/persona.md" "--force replaced an edited persona.md"
assert_grep '"name": "Testbot"' "$SERVER/config.json" "--force lost the server's name"
assert_grep '"web_search": true' "$SERVER/config.json" "--force lost the web search setting"
bash "$TKOC" llama new tiny -o "$SERVER" --force --no-web >/dev/null 2>&1 || fail "tkoc llama new --no-web failed"
assert_grep '"web_search": false' "$SERVER/config.json" "--no-web did not turn web search off"
"$SERVER/serve.py" --dry-run > "$TEST_AREA/llama-dry.out" 2>/dev/null || fail "serve.py --dry-run failed"
refute_grep 'mcp-servers' "$TEST_AREA/llama-dry.out" "serve.py ran websearch.py with web search off"
unset LLAMAKIT_MODELS LLAMA_SERVER
ok "tkoc llama makes a server folder from a local model, with web search, and rebuilds it without losing edits"

# ── dotfiles into the throwaway HOME ────────────────────────────

bash "$PROJECT_ROOT/tools/dotfiles.sh" --dry-run > "$TEST_AREA/dotfiles-dry.out"
assert_grep 'would link' "$TEST_AREA/dotfiles-dry.out" "dotfiles --dry-run described no work"
[[ -e "$XDG_CONFIG_HOME/tkoc" ]] && fail "dotfiles --dry-run created files"
ok "dotfiles --dry-run changes nothing"

bash "$PROJECT_ROOT/tools/dotfiles.sh" > "$TEST_AREA/dotfiles.out"
[[ -L "$XDG_CONFIG_HOME/tkoc/dotfiles/shell.d" ]] || fail "shell.d was not linked"
[[ -L "$XDG_CONFIG_HOME/tkoc/dotfiles/prompt-themes" ]] || fail "prompt-themes was not linked"
[[ "$(cat "$XDG_STATE_HOME/tkoc/prompt-theme")" == fedora ]] \
  || fail "the default prompt theme should be fedora on the Fedora edition"
ok "dotfiles links the managed config and defaults to the fedora prompt"

bash "$PROJECT_ROOT/tools/dotfiles.sh" > "$TEST_AREA/dotfiles2.out"
assert_grep 'already linked' "$TEST_AREA/dotfiles2.out" "re-running dotfiles was not a no-op"
ok "re-running dotfiles is a no-op"

bash "$PROJECT_ROOT/tools/dotfiles.sh" set-theme terminal >/dev/null
[[ "$(cat "$XDG_STATE_HOME/tkoc/prompt-theme")" == terminal ]] || fail "set-theme did not take"
if bash "$PROJECT_ROOT/tools/dotfiles.sh" set-theme no-such-theme >/dev/null 2>&1; then
  fail "an unknown prompt theme was accepted"
fi
ok "set-theme switches themes and rejects unknown ones"

# ── privacy previews at every level ─────────────────────────────

for level in basic strong lockdown; do
  bash "$PROJECT_ROOT/stages/55-privacy.sh" "$level" --dry-run --allow-unsupported \
    > "$TEST_AREA/privacy-$level.out" 2>&1 \
    || { sed 's/^/    /' "$TEST_AREA/privacy-$level.out" >&2
         fail "privacy $level --dry-run failed"; }
  assert_grep 'privacy: remote-access' "$TEST_AREA/privacy-$level.out" \
    "privacy $level did not run the remote-access category"
done
# Each level must be a strict superset of the one below it.
basic_count=$(grep -c '==> privacy:' "$TEST_AREA/privacy-basic.out")
strong_count=$(grep -c '==> privacy:' "$TEST_AREA/privacy-strong.out")
lockdown_count=$(grep -c '==> privacy:' "$TEST_AREA/privacy-lockdown.out")
(( basic_count < strong_count && strong_count < lockdown_count )) \
  || fail "privacy levels are not strictly nested ($basic_count/$strong_count/$lockdown_count)"
ok "privacy previews run at every level and the levels are nested"

# A dry run must not have written anything into the sandbox or HOME.
[[ -e "$TKOC_TEST_ROOT/etc/dnf" ]] && fail "a privacy dry run wrote into the sandbox"

# `tkoc harden` once skipped remote-access on the belief that the firewall stage
# had handled it. It never had, so sshd and remote-desktop agents stayed on.
bash "$TKOC" harden strong --dry-run --allow-unsupported > "$TEST_AREA/harden.out" 2>&1 \
  || { sed 's/^/    /' "$TEST_AREA/harden.out" >&2; fail "tkoc harden strong --dry-run failed"; }
assert_grep 'privacy: remote-access' "$TEST_AREA/harden.out" "tkoc harden skipped the remote-access category"
ok "tkoc harden turns remote access off"
ok "a privacy dry run writes nothing"

if bash "$PROJECT_ROOT/stages/55-privacy.sh" --categories no-such-category \
    --dry-run >/dev/null 2>&1; then
  fail "an unknown privacy category was accepted"
fi
ok "an unknown privacy category is rejected"

# ── state: the snapshot the staging run created ─────────────────

bash "$PROJECT_ROOT/tools/state.sh" list > "$TEST_AREA/state.out"
assert_grep 'tkoc firewall' "$TEST_AREA/state.out" "no snapshot was recorded for the firewall run"
ok "staging a tier records a recovery snapshot"

snapshot_id="$(awk 'NR==2 { print $1 }' "$TEST_AREA/state.out")"
[[ -n "$snapshot_id" ]] || fail "could not read a snapshot id"
bash "$PROJECT_ROOT/tools/state.sh" show "$snapshot_id" > "$TEST_AREA/show.out"
assert_grep 'Captured state:' "$TEST_AREA/show.out" "state show printed no manifest"
ok "state show reads the snapshot back"

bash "$PROJECT_ROOT/tools/state.sh" restore "$snapshot_id" --dry-run --yes > "$TEST_AREA/restore.out"
assert_grep 'dry-run' "$TEST_AREA/restore.out" "state restore --dry-run did not preview"
ok "state restore --dry-run previews without changing anything"

# ── uninstall report ────────────────────────────────────────────

bash "$PROJECT_ROOT/tools/uninstall.sh" > "$TEST_AREA/uninstall.out"
assert_grep 'remove .*etc/nftables/tkoc.nft' "$TEST_AREA/uninstall.out" \
  "uninstall did not notice the staged firewall policy"
assert_grep 'nothing was changed' "$TEST_AREA/uninstall.out" \
  "uninstall without --apply should change nothing"
assert_file "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft"
ok "uninstall reports without applying"

# The host may have firewalld masked. An isolated uninstall must not inspect
# that host state or run systemctl against it, even when --apply is supplied.
mkdir -p "$TEST_AREA/bin"
cat > "$TEST_AREA/bin/systemctl" <<'SYSTEMCTL'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TKOC_TEST_ROOT/systemctl-calls"
if [[ "$*" == 'is-enabled firewalld.service' ]]; then
  printf 'masked\n'
fi
exit 0
SYSTEMCTL
chmod +x "$TEST_AREA/bin/systemctl"
mkdir -p "$XDG_CONFIG_HOME/systemd/user"
touch "$XDG_CONFIG_HOME/systemd/user/tkoc-clamav.timer" \
  "$XDG_CONFIG_HOME/systemd/user/tkoc-clamav.service"
PATH="$TEST_AREA/bin:$PATH" bash "$PROJECT_ROOT/tools/uninstall.sh" --apply > "$TEST_AREA/uninstall2.out"
[[ ! -e "$TKOC_TEST_ROOT/systemctl-calls" ]] \
  || fail "isolated uninstall contacted the real systemd manager"
[[ ! -e "$XDG_CONFIG_HOME/systemd/user/tkoc-clamav.timer" ]] \
  || fail "isolated uninstall left the staged user timer behind"
[[ -f "$TKOC_TEST_ROOT/etc/nftables/tkoc.nft" ]] && fail "uninstall --apply left the policy in place"
refute_grep '# >>> tkoc >>>' "$TKOC_TEST_ROOT/etc/sysconfig/nftables.conf" \
  "uninstall --apply left the boot include behind"
ok "uninstall --apply removes the policy and the boot include"

if [[ -s "$ESCALATIONS" ]]; then
  sed 's/^/    /' "$ESCALATIONS" >&2
  fail "the suite tried to change the real system (each of these would have asked for a password)"
fi
ok "nothing tried to change the real system"

printf '\nall tests passed\n'
