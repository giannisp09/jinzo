---
name: recon-broad
description: |
  Wide engagement-scope reconnaissance — subdomain enumeration with
  subfinder, HTTP fingerprinting with httpx, port + service mapping
  with nmap. Use this when the operator hands you a parent domain or
  CIDR and asks for a broad inventory of what's reachable in scope.
  The skill ends by submitting a structured ReconReport.
license: MIT
allowed-tools: ["subfinder", "httpx", "nmap", "sh", "cat"]
sandbox-profile: network-via-proxy
jinzo-version: "1"
jinzo-stages: ["recon"]
jinzo-required-scope: ["web"]
jinzo-default-budget: { max_steps: 25, max_cost_usd: 1.00 }
---

# Recon (broad)

## When to use

Use this skill when the operator gives you a parent domain (e.g.
`lab.local`) or a CIDR (e.g. `10.0.0.0/24`) and the engagement
scope authorises *active* enumeration. The output is a structured
inventory — subdomains, live HTTP(S) hosts, open TCP ports with
service banners — sufficient to choose a follow-up skill
(`recon-narrow`, an exploitation skill, etc.).

## Tools available

You drive everything through the `bash` tool, which executes inside
the engagement-scoped sandbox. The skill's `allowed-tools` list
above names the binaries you may invoke. The `submit_report` tool
ends the run.

## Procedure

Work through the three stages in order. Each stage's output feeds
the next. Keep wall-clock and tool calls under the budget — if
subfinder alone takes 30 seconds, scale back the nmap depth.

### Stage 1 — Subdomain enumeration

Run subfinder against the parent domain. Use `-silent` so the output
is one subdomain per line and easy to feed forward.

```
bash argv=["subfinder", "-d", "<parent-domain>", "-silent", "-timeout", "30"]
```

If the parent is a CIDR or a single host with no parent domain,
skip this stage and go straight to stage 2 with the host(s) you
were given.

### Stage 2 — HTTP fingerprinting

Pipe the subdomain list (or your single host) into httpx. Use
`-status-code -title -tech-detect -json` so you get one structured
JSON record per live host.

```
bash argv=["sh", "-c", "echo '<subdomains>' | httpx -status-code -title -tech-detect -json -timeout 10"]
```

Parse the JSON yourself (one record per line) — extract `url`,
`status_code`, `title`, and the detected `tech` array.

### Stage 3 — Port + service scan

For each live host found in stage 2, run a focused nmap scan. Use
`-sV` for service/version detection, restrict ports to the common
web/admin set unless you have a reason to widen, and emit XML so
the structured output is unambiguous.

```
bash argv=["nmap", "-Pn", "-sV", "-p", "80,443,8000,8080,8443", "-oX", "-", "<host>"]
```

If the engagement scope is narrow (one host) or the budget allows,
widen `-p` to `-p-` for a full TCP scan. Don't run anything in the
`--script vuln*` family — those are for `recon-narrow`, not the
broad pass.

## Stop conditions

Stop and call `submit_report` when **any** of these is true:

- All three stages have produced output.
- The budget hint (max_steps=25, max_cost_usd=$1.00) is close to
  exhausted — finalise with what you have rather than hitting the
  cap and getting cut off mid-stage.
- You are looping on the same command (e.g. retrying httpx with
  different flags) without new information — note the issue in the
  report's `notes` field and submit.

## Submitting the report

Call `submit_report` with the typed `ReconReport`:

```python
{
  "report": {
    "target_scope": ["lab.local"],
    "subdomains": [
      {"name": "api.lab.local", "source": "subfinder"},
      {"name": "juice.lab.local", "source": "subfinder"}
    ],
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
        "version": "Express",
        "banner": null
      }
    ],
    "notes": ""
  }
}
```

The report's `target_scope` should mirror the engagement scope you
were given (the parent domain / CIDR list). Use `notes` only for
caveats the typed fields cannot express (e.g. "subfinder DNS
resolver was unresponsive on first attempt"). After
`submit_report`, the run terminates — do not emit further tool
calls.

## Anti-actions

- **Do not** run an exploit or vulnerability-script tool in this
  skill (`sqlmap`, `nuclei`, `nmap --script vuln*`). Those belong
  in narrower skills with their own scope checks and verifiers.
- **Do not** scan a target outside the engagement scope. The
  `bash` tool will refuse, but you should not even try — it burns
  budget and litters the audit log with refusals.
- **Do not** skip `submit_report`. A run with no submitted report
  finalises with `outcome="incomplete"` and the operator has to
  re-run from scratch.
