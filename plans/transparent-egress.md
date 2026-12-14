# Transparent egress

Status: built 2026-12-14; the four in-sandbox commands of "Local test" passed
on the host the same day. `--check` and `,omnigent-sandbox.sh claude` not yet
reported.

## Problem

The VM's only way out is the host proxy at `10.0.2.100:3128`. Clients reach
it only if they honour `HTTPS_PROXY`. omnigent 0.25.0's host tunnel does not
(it pins `websockets<15`, which never reads proxy variables), so it cannot
reach its server even when the server is on the allowlist.

## Goal

Any TCP client in the guest reaches allowlisted hosts with no proxy settings.
The host proxy stays the only place that decides; the allowlist stays a list
of names.

## Design

All of it runs in the guest session process (`qemu/guest_egress.py`), set up
as root before the session drops to uid 1000.

1. **DNS stub** on `127.0.0.1:53` (UDP). Every A query gets its own
   placeholder address from `198.18.0.0/15` (reserved for benchmarking, never
   routed). The same name always gets the same address for the session. AAAA
   and other types get an empty answer. systemd-resolved is stopped and
   masked for the session; `/etc/resolv.conf` names the stub.
2. **nftables**, table `ip llm_sandbox_egress`:
   - TCP to `198.18.0.0/15` is redirected to the relay on `127.0.0.1:1023`.
   - UDP port 53 to any non-loopback address is redirected to the stub, so
     clients with a fixed resolver also get placeholders.
   - Any other packet to an address outside `127.0.0.0/8` and `10.0.2.0/24`
     is rejected at once. Before, it was dropped by QEMU and the client
     waited for a timeout.
3. **Relay** on `127.0.0.1:1023`. Port 1023 is below the 1024 floor for host
   MCP forwards, so the two never collide. For each connection it reads the
   original address (`SO_ORIGINAL_DST`), maps it back to the name, sends
   `CONNECT name:port` to the host proxy, and on `200` relays bytes. On any
   other answer it closes the connection. It reuses `network_relay.py`.

Clients that honour `HTTPS_PROXY` keep using the proxy directly; the
variables stay set.

## Security

Root in the guest can change or remove every piece above. That only cuts the
guest's own access: QEMU `restrict=on` still leaves the host proxy as the one
network route out, and the proxy still checks every name against the
allowlist and refuses private addresses. Nothing on the host changes.

Two channels sit outside the network and so outside this design: opted-in
host MCP forwards, and, since 2026-12-14, the vsock device of an omnigent
workspace VM (`plans/omnigent-workspace-vm.md`), through which the guest can
reach any host process listening on AF_VSOCK.

## Limits

- TCP only. UDP (HTTP/3, NTP) is refused; clients fall back to TCP.
- The host proxy allows port 443 only, so other ports (SSH, plain HTTP) are
  refused by the proxy, as before.
- Clients that connect to a literal IP address, or do their own DNS over
  HTTPS, get no name and are refused.
- DNS over TCP is not served; replies are small enough that clients never
  need it.
- A refused connection is accepted locally and then closed, so clients see
  "connection closed" rather than "connection refused". The host proxy's
  decision log records why.

## Failure handling

If setup fails (for example an image without `nft`), the session prints a
warning and continues with proxy-aware clients only, as before.

## Checks

`--check` and image activation add two required checks:

- `transparent_dns`: `denied.invalid` resolves to a placeholder address.
- `transparent_unlisted_refused`: a direct connection to that address reaches
  the relay, the host proxy answers `403`, and the relay closes it.

## Files

- `qemu/guest_egress.py` (new): stub, rules, relay, setup.
- `qemu/sandbox_guest.py`: start it before dropping privileges; pass it to
  `verify`.
- `qemu/guest_verify.py`: the two checks.
- `qemu/sandbox.py`: put `guest_egress.py` on the seed ISO.
- `qemu/images.py`: require the checks.
- `install.sh`: install the module.
- `README.md`: network policy section.
- Tests: `qemu/test_guest_egress.py` (new), plus seed and check lists.

## Local test

Unit tests: `python3 -B -m unittest discover -s qemu -v`.

In a running sandbox (`,llm-sandbox.sh --shell` after `sh install.sh`):

Expected, in order: a `198.18.x.x` address; a real HTTP status such as 404;
for the unlisted name, a connection closed with no data (curl error 35 or
52); for the literal IP, refused at once (curl error 7). The guest shell is
zsh, which reads `#` as an argument, not a comment, so keep comments off
these lines.

```sh
getent hosts api.anthropic.com
curl --noproxy '*' -sS -o /dev/null -w '%{http_code}\n' https://api.anthropic.com/
curl --noproxy '*' -sS https://example.org/
curl --noproxy '*' -sS --max-time 5 https://1.1.1.1/
```

Then `,llm-sandbox.sh --check` and `,omnigent-sandbox.sh claude`.
