#!/usr/bin/env bash
# log-shipping.sh -- keep this machine's logs on this machine
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../lib" && pwd -P)/hardening-common.sh"
hc_category_begin "$@"

hdr "Log shipping"

# Only things that send logs off the machine, or serve them to it. Local logging
# (journald, rsyslog to /var/log, auditd) and model servers are not touched.
for _unit in systemd-journal-upload.service \
             systemd-journal-remote.socket systemd-journal-remote.service \
             systemd-journal-gatewayd.socket systemd-journal-gatewayd.service \
             systemd-netlogd.service fluent-bit.service vector.service \
             filebeat.service promtail.service alloy.service; do
  hc_disable_unit "$_unit" "log shipping"
done
unset _unit

# Forwarding rules are reported, not edited: they are someone's own config.
_root="${TKOC_TEST_ROOT:-}"
_found="$(grep -sHnE '^[^#]*([[:space:]]@{1,2}[A-Za-z0-9[(]|om(fwd|relp))' \
  "$_root/etc/rsyslog.conf" "$_root"/etc/rsyslog.d/*.conf || true)"
[[ -z "$_found" ]] || hc_advise "rsyslog forwards logs off this machine: $_found"
_found="$(grep -sHE '^[[:space:]]*ForwardToSocket=.' \
  "$_root/etc/systemd/journald.conf" "$_root"/etc/systemd/journald.conf.d/*.conf || true)"
[[ -z "$_found" ]] || hc_advise "journald forwards logs to a socket: $_found"
unset _root _found

summary
