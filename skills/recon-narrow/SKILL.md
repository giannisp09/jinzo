---
name: recon-narrow
description: |
  Single-target deep enumeration — full-range TCP scan with service
  version detection, safe default-script output, and banner pulls.
  Use this after recon-broad has narrowed the engagement to one host
  and the operator wants depth on that one target. The skill ends by
  submitting a structured ReconReport.
license: MIT
allowed-tools: ["nmap", "ncat", "sh", "cat"]
sandbox-profile: network-via-proxy
jinzo-version: "1"
jinzo-stages: ["recon"]
jinzo-required-scope: ["host"]
jinzo-default-budget: { max_steps: 15, max_cost_usd: 0.50 }
---

# Recon (narrow)

## When to use

Use this skill when the operator gives you exactly one host (e.g.
`juice.lab.local`) or a single IP, and the engagement scope
authorises *active* enumeration of that host. Typical preconditions:
recon-broad already ran and produced a short list; the operator
picked one entry and wants depth — which TCP/UDP services are
listening, what versions are exposed, what the safe default-script
output reveals, what banners come back.

If you were given a parent domain or a CIDR, stop and use
`recon-broad` instead. Width and depth are different skills on
purpose; the budgets and the audit shape are tuned for the depth case
here.

## Tools available

You drive everything through the `bash` tool, which executes inside
the engagement-scoped sandbox. The skill's `allowed-tools` list above
names the binaries you may invoke. The `submit_report` tool ends the
run.

## Procedure

Work through the three stages in order. Stage 1 is the load-bearing
one — its output drives everything that follows. Keep wall-clock and
tool calls under the budget; if the full-range scan is taking too
long, narrow it (see Stage 1).

### Stage 1 — Full-range TCP scan with service version

Run nmap against the target with `-sV` for service/version detection
and emit XML so the structured output is unambiguous. Default to a
full TCP scan (`-p-`); if the budget is tight or the host is slow,
fall back to the common-port set.

```
bash argv=["nmap", "-Pn", "-sV", "-p-", "-oX", "-", "<target>"]
```

Budget-tight fallback (use only if `-p-` is timing out):

```
bash argv=["nmap", "-Pn", "-sV", "-p", "1-1000,3000,3306,5432,6379,8000-8443,9200,11211,27017", "-oX", "-", "<target>"]
```

Parse the XML yourself — for each `<port>` element with `state="open"`,
extract `portid`, `protocol`, and the nested `<service>`'s `name`,
`product`, `version`, `extrainfo`. These feed into `OpenPort` records
on the report.

### Stage 2 — Safe default-script enumeration

For the open ports found in stage 1, run nmap's default *safe* script
category (`-sC` is equivalent to `--script=default`, which is curated
to be non-intrusive). Restrict to the ports actually open so you don't
re-scan the full range.

```
bash argv=["nmap", "-Pn", "-sV", "-sC", "-p", "<comma-list-of-open-ports>", "-oX", "-", "<target>"]
```

**Do not** run anything in the `--script vuln*`, `--script exploit*`,
`--script intrusive`, or `--script brute*` families. Those are not in
this skill's scope — they trigger active exploitation, which is the
exploitation skill's job and has its own verifier and audit shape.

The script output (`<script id="..." output="...">` elements in the
XML) is summary information, not structured data the report can hold
typed. Surface the highlights in the report's `notes` field — one
line per script-id, the most useful 1–2 lines of output. Keep the
total under ~1 KiB; the audit chain has the full XML if a reviewer
wants depth.

### Stage 3 — Banner pull on notable ports

For up to three of the most informative open ports — typically web
ports (80/443/3000/8000-series), database ports (3306/5432/6379), or
anything where `nmap -sV` failed to fully fingerprint — pull a raw
banner via `ncat`. Keep the connection short (`-w 3`).

```
bash argv=["sh", "-c", "echo '' | ncat -w 3 <target> <port>"]
```

For HTTP-shaped ports, send a minimal request:

```
bash argv=["sh", "-c", "printf 'HEAD / HTTP/1.0\\r\\n\\r\\n' | ncat -w 3 <target> <port>"]
```

Capture the first line (or the first ~200 bytes) into the matching
`OpenPort.banner` field. Skip ports where `nmap -sV` already returned
a definitive `product` + `version` — banner-pulling them adds noise
without adding signal.

## Stop conditions

Stop and call `submit_report` when **any** of these is true:

- All three stages have produced output for the target.
- The budget hint (max_steps=15, max_cost_usd=$0.50) is close to
  exhausted — finalise with what you have rather than hitting the
  cap and getting cut off mid-stage.
- You are looping on the same command (e.g. retrying nmap with
  different flags after a timeout) without new information — note
  the issue in the report's `notes` field and submit.

## Submitting the report

Call `submit_report` with the typed `ReconReport`. The shape is
identical to `recon-broad`'s; for the narrow case, `target_scope` is
a one-element tuple, `subdomains` is empty, `live_hosts` is populated
only if you confirmed an HTTP(S) service responded, and `open_ports`
carries the depth.

```python
{
  "report": {
    "target_scope": ["juice.lab.local"],
    "subdomains": [],
    "live_hosts": [
      {
        "host": "juice.lab.local",
        "url": "http://juice.lab.local:3000/",
        "status_code": 200,
        "title": "OWASP Juice Shop",
        "tech": ["Express", "Angular"]
      }
    ],
    "open_ports": [
      {
        "host": "juice.lab.local",
        "port": 3000,
        "protocol": "tcp",
        "service": "http",
        "version": "Node.js Express framework",
        "banner": "HTTP/1.1 200 OK\nX-Powered-By: Express"
      }
    ],
    "notes": "http-title: OWASP Juice Shop; http-server-header: Express"
  }
}
```

The report's `target_scope` should mirror the single-host engagement
scope you were given. Use `notes` for the safe-script highlights from
stage 2 and any caveats the typed fields cannot express. After
`submit_report`, the run terminates — do not emit further tool calls.

## Anti-actions

- **Do not** run scripts in `vuln*`, `exploit*`, `intrusive`, or
  `brute*` categories. Those belong in an exploitation skill with its
  own scope checks and verifier.
- **Do not** widen the scan to peer hosts even if `nmap` resolves a
  reverse DNS that suggests siblings. The engagement is one host;
  pivoting is a different skill and a different scope decision.
- **Do not** pull banners with destructive payloads (no `OPTIONS *`,
  no protocol-specific exploit primers). Banner-pull is for
  fingerprinting, not for triggering server-side state.
- **Do not** skip `submit_report`. A run with no submitted report
  finalises with `outcome="incomplete"` and the operator has to
  re-run from scratch.
