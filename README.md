# otelcol-upgrade

**What upgrading an OpenTelemetry Collector does to *your* config — and the fixed config. Offline.**

Release notes tell you what changed upstream. This tells you which of those changes hit the config
you actually run, fixes the ones that can be fixed mechanically, and says plainly which ones need a
person. It runs on your machine or in your pipeline: no account, no network, your config goes
nowhere.

```console
$ otelcol-upgrade plan collector.yaml --from 0.157.0 --to 0.164.0 --out collector.0.164.yaml

Upgrade 0.157.0 → 0.164.0: ACTION NEEDED

  ✗ 'kafka': the 'auth.plain_text' block you configured no longer exists in 0.164.0. It was removed
    so the config loads, but what it did is gone — configure its replacement before rolling out.
  ! receiver 'sqlquery' is called 'sql_query' in 0.164.0. 0.164.0 still loads the old name as a
    deprecated alias, so this does not stop the upgrade — rename it before the alias is removed.
    [fixed in the migrated config]
  ! processor 'deltatocumulative' is called 'delta_to_cumulative' in 0.164.0. 0.164.0 still loads
    the old name as a deprecated alias, so this does not stop the upgrade — rename it before the
    alias is removed.  [fixed in the migrated config]
  i 'kafka': 3 new field(s) available in 0.164.0.

1 item(s) need a person — see ✗ above without [fixed].

Migrated config written to collector.0.164.yaml. Comments in the original are not carried over.
```

## Install

```bash
pip install git+https://github.com/OllyStack/otelcol-upgrade
```

Python 3.9+ and PyYAML. Everything else — the engine and the per-version data — is in the package.

## Use

```bash
otelcol-upgrade plan CONFIG --from VERSION [--to VERSION] [--out FILE] [--format text|json|markdown]
otelcol-upgrade plan CONFIG --from VERSION --validate          # also load the result in the real binary
otelcol-upgrade versions                                       # which collector versions this release covers
otelcol-upgrade diff FROM TO                                   # the raw component + parameter delta
```

`--to` defaults to the newest version this release covers.

**`--validate`** loads the (migrated) config in the real target collector — the check a diff can
never replace. It uses `docker run otel/opentelemetry-collector-contrib:<to>` by default; pass
`--image` for another distribution or `--binary /path/to/otelcol` for one you already have.
`${env:NAME}` references are filled with format-correct placeholders (a real variable of the same
name wins), so you never need real secrets to validate. If the binary cannot be run, the command
fails with exit code 2 — **a check that did not run is never reported as a pass.**

### Exit codes

| Code | Meaning | In a pipeline |
|---|---|---|
| 0 | Safe — nothing blocking remains (with the migrated config, if one was produced) | proceed |
| 1 | Needs a person — something was removed with no automatic replacement, or a field you set changed type | stop, read the report |
| 2 | Could not answer — bad input, a version this release has no data for, or `--validate` could not run | fix the invocation |
| 3 | The real collector binary rejected the result (`--validate`) | stop, read the binary's error |

### What the findings mean

- **✗ blocking** — the target version rejects this as written: a component or a field you set no
  longer exists, or a field you set changed type. Fixed automatically when it is a rename.
- **! warning** — it still loads, but something you rely on moved: a type that was renamed and
  still loads under its old name as a deprecated alias (the rename is applied to the migrated
  config anyway), or a stability that regressed.
- **i info** — a new field you may want. Never alarming.
- **NOTE** — behaviour a config diff cannot show: a state format, a metric type, a rollback hazard.
  Shown only when your config uses the component it concerns.

Renames come from a curated map first, then from one inferred class only: names identical with
separators removed (`awscloudwatch` → `aws_cloudwatch`), which is how upstream normalises them.
Anything looser would invent a migration, so anything else is reported, not guessed.

## Fleet managers

The tool produces a file; your fleet manager already knows how to ship a file. Gate the rollout on
the exit code, then push config and version **together**:

```yaml
# GitHub Actions / any CI
- run: pip install git+https://github.com/OllyStack/otelcol-upgrade
- run: otelcol-upgrade plan otel/config.yaml --from "$CURRENT" --to "$TARGET" --out otel/config.yaml --validate --format markdown >> "$GITHUB_STEP_SUMMARY"
```

- **Helm / OpenTelemetry Operator:** bump `image.tag` (or `spec.image`) and replace the config in
  the same commit; a new binary on an old config is exactly the failure this prevents.
- **Ansible, Chef, Puppet, SCCM:** run `plan` on the control node, template the migrated file, and
  roll the package and the file in one play. Canary first — some changes are one-way (see NOTE).
- **OpAMP-managed fleets:** push the migrated config as the remote config and the new package
  through your server's package offer, same order.

## Limits, stated plainly

- **Coverage is the versions listed by `otelcol-upgrade versions`.** A `--from` older than that is
  refused, not approximated: a diff from a later baseline would miss every change before it.
- **Comments are not preserved** in the migrated file (key order is). Review the diff before you
  commit it.
- **Data is from `otelcol-contrib`.** Core and vendor distributions are subsets of it, so findings
  apply to them; use `--image`/`--binary` to validate against your actual distribution.
- A diff cannot prove a rename. What it cannot prove, it reports for a person to decide.

## Where the data comes from

Each release ships, per collector version, the component list (from that release's own binary) and
every component's default configuration (from an OCB build of that release), plus a hand-curated map
of renames and behaviour notes taken from upstream changelogs. `otelcol-upgrade --version` prints the
build date and covered versions. The same engine answers [ollystack.com](https://www.ollystack.com)'s
hosted `/api/v1/upgrade`, so the offline answer and the hosted one agree.

## License

Apache-2.0. "OllyStack" is a trademark and is not licensed with the code.
