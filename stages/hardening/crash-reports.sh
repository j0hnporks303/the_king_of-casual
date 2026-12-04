#!/usr/bin/env bash
# crash-reports.sh -- stop core dumps and crash dialogs from retaining process memory
set -Eeuo pipefail
source "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../lib" && pwd -P)/hardening-common.sh"
hc_category_begin "$@"

hdr "Crash dumps"

# systemd-coredump keeps full process memory in /var/lib/systemd/coredump by
# default: a copy of whatever the process had in RAM. Storage=none stops that, but
# it still writes the command line and environment to the journal.
hc_drop_in /etc/systemd/coredump.conf.d 90-tkoc-no-storage.conf \
'# Managed by tkoc: keep crash dumps out of persistent storage.
[Coredump]
Storage=none
ProcessSizeMax=0' "systemd-coredump storage"

# The kernel-side limit, so nothing writes a dump even if the handler changes.
# So the handler goes too. Fedora's 50-coredump.conf puts it back at every boot,
# which is why this needs a file that sorts after it and not just the live value.
hc_set_sysctl kernel.core_pattern "|/bin/false" "kernel core pattern"
hc_drop_in "${TKOC_TEST_ROOT:-}/etc/sysctl.d" 90-tkoc-core-pattern.conf \
'# Managed by tkoc: no crash handler, so crashes leave nothing in the journal.
kernel.core_pattern = |/bin/false' "kernel core pattern at boot" none
hc_set_sysctl fs.suid_dumpable 0 "setuid core dumps"

# DrKonqi is KDE's crash dialog; it offers to upload a backtrace to bugs.kde.org.
hc_set_kconfig kdeglobals DrKonqi IgnoreAllKdeCrashes true "KDE crash dialog"

summary
