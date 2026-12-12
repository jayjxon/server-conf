# President host: firewall, IPv6, exit node, memory

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Host firewall

There is no `ufw`. Do not add one: `ufw enable` flushes the tables, taking docker's
`DOCKER-*` chains, tailscale's `ts-input`/`ts-forward` and the Oracle image's
`InstanceServices` metadata rules with it. The firewall is the file-based iptables ruleset the
Oracle image ships, loaded by `netfilter-persistent` (`/etc/iptables/rules.v4`,
`rules.v6`), and that file is the source of truth.

-   `rules.v4`: `INPUT` allows loopback, established traffic, icmp, `22/tcp` and jumps
    `ts-input` for tailscale; the last rule rejects everything else. There is deliberately no
    `80`/`443` rule — docker's DNAT sends published ports through `FORWARD`/`DOCKER`, never
    through `INPUT`, so adding them only widens what a host process could bind.
-   one extra accept in `rules.v4`: TCP `8443` from docker's pool (`172.16.0.0/12`), so the
    pterodactyl panel container can reach Wings on the host (see the Pterodactyl section).
    Without it the panel's daemon calls answer `504` - the container's connection to the
    host address falls through to the final reject (`Host is unreachable`).
-   `rules.v6`: originally `-P INPUT ACCEPT` with no rules (the cloud image ships an empty
    file), i.e. wide open if the instance ever got a global IPv6 address. It now mirrors v4 —
    loopback, established, icmpv6, `tailscale0`, `22/tcp`, reject the rest — **plus** an
    `80`/`443` accept that v4 must not have; the reason is in the IPv6 section. Applied
    append-only in the live table so docker and tailscale chains are untouched.
-   `rpcbind` is masked. Nothing here mounts nfs/cifs, and port `111` was the only listener
    that nothing needed.
-   Changing these files does not change the live rules: `iptables-restore < file` (or
    `systemctl restart netfilter-persistent`) applies them. Test with `--test` first; a restore
    flushes the table, which is why the live edits were appended instead.

## IPv6

The instance has a global IPv6 address and serves the stack over it; traefik needed no change
(its entrypoints are `:80`/`:443`, so it already listens on `[::]`).

-   **OCI side, not tracked here.** The VCN and subnet have an IPv6 CIDR, the VNIC an address,
    the subnet route table `::/0` → internet gateway, and the security list ingress `tcp 80,443`
    and ICMPv6 from `::/0`. The list as shipped had two **stateless** allow-all rules; they are
    gone, so every row is stateful, and the egress list keeps an allow for `::/0`. A missing
    egress rule is the failure worth recognising: the host's own outbound v6 times out even
    though `ip -6 route get` picks the right source address, and an inbound connection dies at
    the SYN-ACK, which looks like traefik is broken. Verified 2026-11-29 — `curl -6
    https://ipv6.icanhazip.com` on the host returns the host's own address.
-   ICMPv6 must stay open in both the host rules and the security list: packet-too-big and
    unreachable are what path MTU discovery runs on, and the VNIC carries `mtu: 9000` against a
    1500-byte internet.
-   `/etc/netplan/60-ipv6.yaml` pins `/64` of the address OCI assigned to the VNIC (the
    `ipv6Addresses` entry in the instance's VNIC details — not reproduced here) and a static
    default route via the VCN router's link-local address, the one `ip -6 route show default`
    prints as `via` right after the address is attached. The address is static on purpose:
    SLAAC would derive its own interface id, and the VCN drops packets sourced from an address
    it did not assign.
-   `accept_ra` cannot be relied on here: with `net.ipv6.conf.all.forwarding=1` (the exit node)
    systemd-networkd holds `net.ipv6.conf.enp0s6.accept_ra` at 0 (`all` is 1), so a
    `net.ipv6.conf.enp0s6.accept_ra=2` sysctl drop-in (tried, then removed) is overridden. An
    RA-derived default route can appear and then expire with its lifetime; the static route
    (`metric 1024 onlink`) is the one guaranteed to stay, and without it the address has no way
    out.
-   **v6 peers lose attribution.** Docker publishes v4 ports with DNAT, so the packet never
    enters `INPUT` and the peer address survives. There is no v6 DNAT (the container networks
    are IPv4-only), so the kernel hands v6 connections to `docker-proxy`'s `[::]` listener and
    traefik sees the docker bridge gateway — inside its trusted range. Every v6 client therefore
    shares one rate-limit bucket and its `X-Forwarded-For` is trusted (authentik does not use it
    for policy, so this only flattens rate limiting). Giving the daemon IPv6 container networks,
    so v6 is DNAT'd too, is what would fix it.
-   Cloudflare: `AAAA` records for the apex host and its wildcard, pointing at the VNIC address
    and DNS-only like the existing `A` records.

## Exit node

The exit node (`president/exit-node`, hostname `outside`) is a node of **this** headscale, not
of Tailscale's cloud: `TS_EXTRA_ARGS` carries `--advertise-exit-node --login-server
https://connect.DOMAINNAME` and the key is a headscale preauth key minted with `--tags
tag:exit`. It used to log into `controlplane.tailscale.com`; a node's stored state names one
login server and is never re-authenticated against another, so switching either way means
clearing `${APP_ROOT}/tailscale/data` (and removing the stale machine in whichever control
plane is left behind).

Approval of the advertised `0.0.0.0/0` + `::/0` comes from `autoApprovers.exitNode: [tag:exit]`
in `policy.hujson`, so it survives a re-registration; a hand-run `headscale nodes
approve-routes -i <id> -r 0.0.0.0/0` would not. Verify with `headscale nodes list` (tags
`tag:exit`) and `headscale nodes list-routes` (both families approved). Headscale then offers
the node to every client in the tailnet; the file's legacy `acls` accept-all covers
`autogroup:internet`, so no extra grant is needed to *use* it — if that ever stops working, an
`autogroup:internet` entry in the policy's `grants` is the switch.

It runs with `network_mode: host` and `TS_USERSPACE=false`: userspace networking cannot forward
packets, so it cannot act as an exit node. It needs `NET_ADMIN`, `NET_RAW`, `/dev/net/tun` and
the host's `/lib/modules` (tailscaled creates its own iptables chains for forwarding, and
without the modules it logs `modprobe: can't change directory` and every packet is dropped).
Clients select it with `tailscale set --exit-node=outside`.

Forwarding is a host sysctl, not a container setting: `/proc/sys` is read-only inside the
container, and the node shares the host's netns, so `net.ipv4.ip_forward` and
`net.ipv6.conf.all.forwarding` come from `/etc/sysctl.d/99-tailscale-exit-node.conf` on the
host. With IPv6 forwarding off, tailscaled reports `Subnet routing is enabled, but IP
forwarding is disabled` and the node stays at `ExitNodeOption: false` — advertising
`0.0.0.0/0` and `::/0` in prefs is not enough for it to be offered. That drop-in is host
state and is not tracked here; recreate it on a fresh host before approving the node.

## Memory

The host has no swap by default and no per-container memory limit, so a leaking process takes
`sshd` and traefik with it. That is exactly what happened on 2026-12-04: the kernel OOM-killed
`python3` at 15-18 GB four times in ten minutes, sshd started dropping connections at
`Maxstartups`, and the box stopped answering while still completing TCP handshakes — the
console history was useless because this image only writes early boot to the serial console.

-   The leak was an unbounded `response.read()`: the library's prefetch fetches segments
    through `UpstreamPool.fetch`, which read the body whole with no ceiling. It now refuses
    anything over `MAX_BODY_BYTES` (`PROXY_MAX_SEGMENT_BYTES`, 64 MB) with a transient
    `ProviderError`, so a broken segment fails and the client moves to the next source. The
    gateway's master read and the anime manifest read carry the same 8 MB cap.
-   Every service that can grow has `mem_limit`/`memswap_limit` in its compose file (library
    and anime-library 2 GB, stream-gateway and catalog 1 GB, remux 8 GB, dispatcharr 4 GB).
    A leak now dies inside its own cgroup and `restart: unless-stopped` brings it back.
-   `sshd` keeps `MemoryMin=512M` and `OOMScoreAdjust=-1000` from
    `/etc/systemd/system/ssh.service.d/oom.conf`, and the host has an 8 GB `/swapfile` with
    `vm.swappiness=10`. All three are host state, not repo state: recreate them on a fresh host.
-   To name a leaker after the fact, read `memory.peak` in the container's cgroup
    (`/sys/fs/cgroup/system.slice/docker-<id>.scope/memory.peak`): it survives the usage
    dropping back, and is what pointed at the library's prefetch above.
