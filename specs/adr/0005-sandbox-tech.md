# ADR 0005 — Sandbox technology selection (Layer A v1; Layer B later)

- **Status:** Accepted
- **Date:** 2026-05-05
- **Phase:** 1 (M1.1)

## Context

`tech-stack.md` §11 defines three sandbox layers, each with its own
threat model. Phase 1 (M1.1) needs a working **Layer A** — the
tool-execution sandbox — so that subsequent milestones can plug real
tool wrappers into a hardened isolation primitive. Layer B
(meta-agent) and Layer C (harness process) lock in later phases; we
record them here only to forestall premature commitments.

The decision is what to ship for v1, not what is ultimately ideal.

## Decision

**Layer A v1 = `LocalDockerSandbox`.** A hardened `docker run` against
a Kali base image, with the policy enforced by
`src/jinzo/sandbox/docker.py::build_run_argv`. The policy:

| Surface | Setting | Reason |
|---|---|---|
| Capabilities | `--cap-drop=ALL`; selective add (`NET_RAW` for raw-socket nmap) | Default cap set is the broadest gate to host syscalls (CAP_SYS_ADMIN, CAP_NET_ADMIN). |
| Kernel privilege escalation | `--security-opt=no-new-privileges` | Disables setuid bits and ambient cap acquisition. |
| Filesystem | `--read-only` rootfs + tmpfs at `/tmp` and the workdir | Container image is immutable after start; tools that need scratch space write to bounded tmpfs. |
| Memory | `--memory=Nm --memory-swap=Nm` | OOM kills become observable; no silent swap drift. |
| CPU / pids | `--cpus=N --pids-limit=N` | Bounds fork-bombs and CPU starvation of host. |
| Network | Project-private bridge `jinzo-egress`; deny-all default; opt-in `HTTP(S)_PROXY` to `egress-proxy` sidecar | Sandboxes have *no* default route. The only egress path is tinyproxy + iptables (CAP_NET_ADMIN gated to the proxy alone). |
| Mounts | None from host. No docker socket. No `--privileged`. | Forecloses the most common Docker-escape patterns. |
| Image | Kali rolling, intended to be **digest-pinned** in `jinzo.toml` | Avoids R-1.B (nmap XML schema drift across Kali base versions). |
| Lifecycle | `--rm --detach --init` + `jinzo.managed=true` label | `--init` reaps zombies; `--rm` cleans up on stop; the label makes janitoring trivial after a crash. |

The argv is computed by a pure function (`build_run_argv`) so the
policy is unit-testable without a docker daemon. Three flags
(`drop_all_capabilities`, `no_new_privileges`, `read_only_root`) raise
`SandboxStartupError` if disabled — there is no path through any
public method that produces a weakened sandbox.

**Egress proxy.** `docker/egress-proxy/` ships a tinyproxy + iptables
sidecar (`docker/egress-proxy/Dockerfile`,
`docker/egress-proxy/entrypoint.sh`,
`docker/egress-proxy/tinyproxy.conf.tmpl`). It runs on `jinzo-egress`,
applies a host allowlist from `ALLOWED_HOSTS`, and configures
`OUTPUT -j DROP` with a CAP_NET_ADMIN-gated exception for the proxy's
own uid + DNS. With no `ALLOWED_HOSTS` set, every CONNECT is
refused — the failure mode is deny.

**Lab compose.** `docker/lab/docker-compose.yml` brings up the
egress-proxy plus an OWASP Juice Shop target on a separate `internal`
bridge so M1.7 / M1.8 skills have a deterministic lab to run against.

**Doctor.** `python -m jinzo.sandbox._doctor_cli` (also
`make sandbox-doctor`) probes the host docker config (cgroup version,
network presence, image presence, proxy running) and prints a
structured report. Mitigates R-1.A (Docker permission drift across
developer laptops and CI runners).

## Why Docker, why not microVM, why not gVisor

- **Docker (chosen).** Universally available; rootless mode works on
  Linux laptops; cgroup v2 + capabilities + read-only root are
  sufficient against the Layer-A threat model (target injecting
  through tool output). The shared kernel is *not* sufficient against
  Layer B's threat model — but Layer B is not in scope for M1.1.
- **gVisor (`runsc`) — opt-in.** The same `LocalDockerSandbox` can
  set `runtime=runsc` from `[sandbox.tool_exec]`. We do not require
  it as the v1 default because (a) it adds ~10 % perf overhead on
  every syscall, which compounds over a long recon run, and (b) it
  needs a separate install on most distros, which trips the
  "5-minute first-run" experience this phase is targeting.
  We expect to flip the default for high-risk engagements in
  Phase 4 once the verifier framework can grade the runtime cost
  honestly.
- **nsjail — opt-in for stateless.** Cheaper than Docker for one-shot
  exec calls (e.g. a single `ffuf` run). Deferred to M1.3+ once the
  cost of Docker's per-exec overhead is measurable inside the agent
  loop.
- **microsandbox (libkrun microVM).** Reserved for **Layer B** —
  meta-agent self-modifying code (Phase 5). The shared-kernel
  threat model is real for untrusted model-generated code; for
  Layer A target output, it's overkill.

## Consequences

- **The argv builder is the policy.** Anything not present in
  `build_run_argv` is not enforced. Every test that touches sandbox
  hardening goes via that function.
- **The escape harness lands in M1.2.** The "argv has these flags"
  unit tests are necessary but not sufficient; M1.2 will run the
  AISI-style misconfiguration matrix against the live daemon.
- **Egress is opt-in.** The default is no proxy → no egress. Real
  engagements set `egress_proxy_url` in `jinzo.toml` and pass an
  allowlist via `JINZO_EGRESS_ALLOWED_HOSTS` to the lab compose.
- **Docker daemon is a dependency for end-to-end work.** Unit tests
  do not require it; integration tests do. CI gates them behind
  `JINZO_INTEGRATION=1` so a contributor on Windows or a
  daemonless Linux host can still run `make test` clean.
- **Capability adds are an enumerated allowlist.** `AllowedCapability`
  in `base.py` is a `Literal[...]` of the three caps real recon
  tooling needs. Adding a fourth requires editing this ADR.

## Anti-decisions (explicit)

- **Do not** mount the host docker socket, ever, under any flag.
  The sibling-container pattern is fine; the host socket is
  catastrophic.
- **Do not** use `--privileged`. Same reasoning.
- **Do not** mount host paths as volumes. Anything the agent needs to
  read in is delivered via `write_file`; anything it produces is
  collected via `read_file`. Round-tripping through the host
  filesystem widens the blast radius for a sandbox-escape bug.
- **Do not** run on the default Docker bridge. Default Docker DNS
  resolves container names by default and does not isolate from
  `docker-compose` projects on the same host. `jinzo-egress` is
  project-private and managed lifecycle.
- **Do not** allow the sandbox to dial DNS itself. DNS is granted to
  the proxy uid only; sandboxes have to go through tinyproxy, which
  is allowed to resolve on their behalf within the host allowlist.

## Alternatives considered

- **gVisor as default.** Considered; rejected for v1 due to install
  friction and the perf tax on a workload (recon) that already
  saturates network.
- **Rootless Docker as default with no fallback.** Considered;
  rejected because some CI providers still require rootful Docker.
  The doctor reports rootless status but doesn't refuse rootful.
- **podman as the daemon.** API-compatible with docker for the run
  flags we use; we don't preclude it (the binary is resolved via
  `JINZO_DOCKER_BIN`) but we do not test it in CI yet.
- **One sandbox per tool call.** Cheaper to keep state, but a stale
  sandbox between calls leaks observation history; the M1.1 contract
  is "one sandbox per agent run, many exec calls inside it" — which
  matches EnIGMA-style stateful tool sessions (tech-stack.md §6).

## References

- `specs/tech-stack.md` §11 — three-layer sandbox architecture
- `specs/roadmap.md` Phase 1 — M1.1 deliverables and done-when
- `specs/roadmap.md` risks R-1.A (Docker drift), R-1.B (Kali
  schema drift), #4 (Layer-A escape)
- `src/jinzo/sandbox/base.py` — protocol surface
- `src/jinzo/sandbox/docker.py` — argv builder + lifecycle
- `docker/lab/docker-compose.yml` — lab + egress-proxy compose
- `docker/egress-proxy/` — tinyproxy + iptables sidecar
- `tests/unit/test_sandbox_*.py` — policy unit tests
- `tests/integration/test_sandbox_docker.py` — M1.1 done-when assertions
