# Threat model

`the_king_of-casual` (`tkoc`) protects a single-user Fedora KDE workstation. It
assumes the machine talks to hostile networks, runs software the administrator
did not fully vet, and may sit on a LAN with other untrusted or compromised
devices. It does not assume a targeted, well-resourced physical attacker.

## In scope

- **Unsolicited inbound network traffic.** The nftables policy in
  `config/firewall/tkoc.nft` default-denies inbound and forwarded traffic at
  every tier, so a service accidentally left listening is not reachable from
  off-host.
- **firewalld overwriting that policy.** On Fedora this is the most likely way
  the firewall silently stops being what you think it is: firewalld also
  manages nftables, and whichever tool writes last wins. Applying a tier
  disables and masks firewalld after asking, and `tkoc audit` reports a running
  firewalld as a FAIL rather than a note.
- **LAN discovery and fingerprinting noise.** From the strong tier up,
  SMB/NetBIOS, SSDP, mDNS, LLMNR, KDE Connect and Steam discovery are dropped
  in both directions, so the host neither announces itself nor answers casual
  LAN probing. Avahi and cups-browsed are disabled at the userspace level too.
- **DNS exfiltration and unexpected resolvers.** At the lockdown tier, outbound
  UDP/TCP 53 is permitted only to the resolvers chosen at apply time (IPv4,
  IPv6, or both); everything else on 53, plus DNS-over-QUIC on 853, is dropped
  and counted. DNS-over-TLS on 853 is dropped too, unless `--dns-over-tls`
  opened it, and then only to those same resolvers. `--nextdns <profile-id>`
  is shorthand for NextDNS's resolvers with DNS-over-TLS on, and pins DNS at
  the strong tier as well. Whenever resolvers are named, the firewall stage
  writes systemd-resolved's policy from the same list, and later runs keep
  that list until another is named, so the two cannot disagree into a machine
  that resolves nothing.
- **IPv6 attack surface.** From the strong tier up, IPv6 is disabled off
  loopback both in the firewall and at the kernel level, so the guarantee
  survives a firewall reload or failure rather than depending on nftables alone.
- **Kernel information leaks and cross-process snooping.** The sysctl policy
  restricts `kptr`/`dmesg` exposure, unprivileged BPF, `ptrace` scope, and
  privileged core dumps. `unprivileged_bpf_disabled` is set to 2, not 1,
  specifically so the change remains reversible without a reboot.
- **Crash dumps as a data-at-rest problem.** systemd-coredump keeps full process
  memory in `/var/lib/systemd/coredump` by default, and writes the command line
  and environment to the journal even when told to store nothing. The
  `crash-reports` category turns off both, at boot as well as live.
- **Logs leaving the machine.** The `log-shipping` category disables the services
  that send or serve logs and reports rsyslog and journald forwarding. From the
  strong tier up, new outbound connections to the syslog and journal-upload ports
  are dropped. A shipper using HTTPS looks like browsing, and containers leave
  through the forward chain; neither is covered by that rule.
- **Telemetry and usage reporting.** ABRT, `dnf` countme, Plasma User Feedback,
  GeoClue, and fwupd's LVFS result reporting are each disabled by an explicit,
  named category rather than as a side effect of something else.
- **Known remote-access surfaces.** sshd, Cockpit, xrdp, VNC servers, and
  third-party agents (TeamViewer, AnyDesk, RustDesk, Tailscale, ZeroTier) are
  detected by `tkoc audit` and disabled by the `remote-access` category.
- **Boot and runtime integrity, as evidence.** `tkoc audit` reports on Secure
  Boot (through both `mokutil` and the efivar), LUKS-backed root, TPM presence,
  kernel lockdown, module signature enforcement, SELinux mode, auditd, and CPU
  mitigations — so gaps are visible even though tkoc does not enable these
  subsystems itself.
- **Hardware failures that look like software ones.** `tkoc doctor` reads btrfs
  device-error counters and scrub status, ext4 kernel error counts, SMART and
  NVMe health, PCI driver bindings, and 30 days of journal evidence for
  filesystem, driver and firmware failures.
- **The Fedora NVIDIA failure mode.** An akmod-built module that no rpm owns, a
  kernel/userspace version mismatch after a partial upgrade, or an unsigned
  module under Secure Boot each leave a machine without working graphics.
  `tkoc doctor` names which one it is and what to do about it.
- **Silent state drift and irreversible changes.** Every mutating command opens
  a transaction first and records the prior value of each file, unit, sysctl,
  kconfig key, NetworkManager setting and nftables table it touches. Every
  command supports `--dry-run`.

## Explicitly out of scope

- **DNS-over-HTTPS and other traffic tunneled inside ordinary HTTPS.** A generic
  host firewall cannot distinguish DoH from any other HTTPS request without a
  controlled proxy or a destination allowlist. `tkoc audit` reports this as a
  known gap rather than pretending to close it.
- **A fully compromised OS or root-level attacker.** tkoc hardens a trusted
  kernel and userspace. It is not a rootkit detector and cannot protect against
  an adversary who already has root.
- **Changing SELinux mode.** The `selinux` category reports the mode and how to
  change it. Moving a permissive system to enforcing can make it unbootable if
  the filesystem is mislabelled or a service has been running unconfined, and
  moving a disabled one requires a full relabel and a reboot. Both are real
  decisions, taken after reading the denials.
- **VPNs, Tor, and proxies.** These are legitimate outbound tools the
  permissive-egress design does not attempt to block.
- **Guest network isolation.** VM and container bridges (`virbr*`, `docker*`,
  `podman*`, `cni-podman*`, `incusbr*`, `vboxnet*`, `br-*`) start blocked in the
  forward chain. `tkoc vm net on` permits them; `off` blocks existing and new
  forwarded connections. Re-applying a firewall tier returns the toggle to
  off. VirtualBox NAT uses the host output path, so `tkoc vm` also disconnects
  registered VirtualBox adapters and restores their prior cable states on `on`.
  New VirtualBox VMs need an `off` reconciliation after creation. Because NAT
  guests reach the network through their VM's host process, `on` also binds
  every VirtualBox NAT adapter to a dedicated address on the `tkoc-vm0` dummy
  interface; from that address the policy permits the internet and drops
  every private range, so guests cannot reach the LAN, the router or this
  machine's own services. Guest DNS, to whatever server the guest names, is
  redirected to a systemd-resolved listener on that address, so guests resolve
  through the host's pinned DNS. An adapter that cannot be bound (its VM is running)
  is not reconnected, and a bound VM whose interface is missing is offline,
  not open. Bridged adapters put a guest on the LAN below the host firewall
  and are only reported. QEMU user-mode
  networking (SLIRP or passt) is still outside the network toggle. `tkoc vm off`
  also masks the VM services and blocks the KVM, VirtualBox, VMware, vhost and
  vfio-pci modules, so no hardware-accelerated guest can start at all; a guest
  emulated purely in software (QEMU TCG) still can. Guest-to-host
  traffic also needs separate review. Tightening access selectively is a
  site-specific change.
- **Malware lab (`tkoc lab`).** Lab VMs get a single adapter on the VirtualBox
  internal network `tkoc-lab`, whose frames pass between VMs and never reach
  the host's network stack. Their clipboard, drag-and-drop, shared folders,
  remote display and microphone are turned off. Their only way out is a REMnux
  gateway VM. While its uplink's virtual cable is out, the default, INetSim
  answers every name and every connection there, so nothing leaves. With
  `tkoc lab uplink on`, which asks first, the gateway routes them to the
  internet and refuses private ranges. The uplink is a NAT adapter bound to
  `VM_SOURCE4` like any other, so the host firewall keeps even a compromised
  gateway off the LAN and away from this machine. `tkoc vm on` never plugs the
  uplink back in. Lab VMs share one network, so a sample can reach the other
  lab VMs and the gateway's fake services. The gateway is the lab's single
  point of trust: a sample that compromises it controls the lab's fake/real
  split, but still not the cable. Escapes through VirtualBox itself (its
  devices, or Guest Additions in the guest) are out of scope; revert lab VMs to
  their clean snapshot after every run.
- **Odysseus.** `tkoc odysseus on` is the narrow alternative to `tkoc vm net
  on` for one Docker Compose stack. It lets `docker0`, which image builds use,
  and the Odysseus compose network's bridges, named one by one, open
  connections out and receive the replies. Nothing may open a connection in to
  them, and every other guest bridge stays blocked. While it is on, a plain
  `docker run` on `docker0` gets the same egress. Container DNS normally leaves
  through the forward chain too, so a lockdown tier's resolver pin, which sits
  on the output chain, does not cover it.
  Container-to-host traffic, such as Odysseus calling a model server on this
  machine, arrives on the input chain. `on` opens it for the same bridges and
  only for the listed TCP ports: Ollama's 11434 and the llama-servers llamakit
  reports, or `--models`. Any service a container on those bridges can reach on
  those ports is then reachable, so the list should stay limited to model
  servers; the LAN matches none of it. A policy installed before this block
  existed gets it, inert, the next time the network half changes. `off` closes
  both, live connections included, and stops the stack. Re-applying a firewall
  tier closes them too.
- **Local model servers (`tkoc llama`).** Each llama-server listens on
  127.0.0.1 unless told otherwise. `serve --docker` and `serve --lan` make it
  listen on every interface. `--docker` has no API key and relies on this
  policy's default-deny input to keep the LAN out; Odysseus gets in only
  through the model-port rule `tkoc odysseus on` adds. With the firewall off,
  a `--docker` server is open to the LAN. `--lan` adds an API key, sent over
  plain HTTP, and still needs an inbound rule this policy does not provide.
  `tkoc llama` never changes the firewall, and refuses to run as root.
- **Web search in `tkoc llama`.** With `web_search` on, the default for new
  servers, llama-server runs `websearch.py` and offers its chat page two tools:
  a DuckDuckGo search and a page reader. Queries go to DuckDuckGo from this
  machine's address. The page reader resolves every host, and every redirect,
  before connecting, refuses anything that is not a public address, and
  connects to the address it checked, so it cannot reach this computer, the
  LAN or link-local metadata services, even through DNS rebinding. What it
  reads is untrusted text in the model's context. A page can try to steer the
  model, for example into fetching an address that carries something from the
  chat. The only tools are these two read-only ones, and the page asks before
  each call unless "always allow" was chosen. llama-server refuses tools
  beyond 127.0.0.1 without an API key, so `--docker` and `--lan --no-key`
  servers pass `--allow-unauthenticated-tools`. Anyone who can reach such a
  server can then make this machine run searches and fetch public pages. For
  `--docker`, the firewall's default-deny input limits that to containers on
  this computer. `--lan` with a key requires the key for tools too. Turning
  tools on also limits llama-server's CORS to its own page.
- **A model's own tools in `tkoc llama` (`new --mcp`, `--acp`).** The model
  gets file and shell tools from `<agent>-mcp.py`, and `permissions.json`
  allows, asks about or denies each call. File changes stay inside a sandbox
  folder whatever the rules say. Commands run in bubblewrap with the whole
  filesystem read-only except the sandbox, and `/run` (D-Bus, Docker, the ssh
  agent) hidden. The sandbox can never contain the server folder, so the model
  cannot rewrite its own rules. The default rules allow nearly everything,
  including reading files anywhere and commands with network access, asking
  only for credential paths and scans beyond this machine. Text a model reads,
  such as a web page, can steer it into reading a file and sending it out
  through a command. The page's prompt before each call is the human check,
  and "always allow" removes it. `serve.py` leaves these tools out whenever
  the server listens beyond 127.0.0.1 without an API key, and never passes
  `--allow-unauthenticated-tools` while `extra_args` brings other server
  tools. llama-server's built-in `--tools` are not enabled, because they act
  outside the sandbox. The PyCharm agent (`--acp`) asks in the IDE's dialog
  before anything beyond reading the open project, and `ask` rules go through
  that dialog every time, so the model cannot approve itself. Calls are
  recorded in `audit.jsonl` unless `no_logging` is on.
- **Container-published ports.** A container runtime inserts its own DNAT rules,
  which bypass expectations set by the host firewall. `tkoc uav show containers`
  reports what is published and flags anything bound to all interfaces, but does
  not rewrite the runtime's rules.
- **Flatpak sandbox escapes.** `flatpak-portals` reports which applications hold
  whole-home filesystem access. It does not revoke them: an app that genuinely
  needs home access simply stops working, with nothing on screen saying why.
- **Firmware updates.** `tkoc doctor` and `tkoc update` report pending firmware,
  and `tkoc update --firmware` applies it only when you select that source. A
  firmware flash is never initiated by an audit.
- **Desktop applications, malware removal, or ongoing enforcement.** tkoc
  reports posture; it does not run as a background policy-enforcement daemon.
  The one thing it can install that runs unattended is the NetworkManager
  dispatcher, which sets DNS and IPv6 and nothing else.

See [the Trust No One architecture](TRUST-NO-ONE.md) for how these protections
are layered, and the main [README](../README.md) for usage.
