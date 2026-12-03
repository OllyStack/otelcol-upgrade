"""otelcol-upgrade — what upgrading an OpenTelemetry Collector does to your config, offline.

    otelcol-upgrade plan config.yaml --from 0.157.0 [--to 0.164.0] [--out migrated.yaml]
    otelcol-upgrade plan config.yaml --from 0.157.0 --validate          # + load it in the real binary
    otelcol-upgrade versions                                            # what this release covers
    otelcol-upgrade diff 0.157.0 0.164.0                                # the raw version delta

Exit codes — stable, so a pipeline can branch on them:
    0  safe: nothing blocking remains (with the migrated config, if one was produced)
    1  needs a person: something was removed with no automatic replacement, or a set field changed type
    2  could not answer: bad input, a version this release has no data for, or --validate could not run
    3  the migrated config was REJECTED by the real collector binary (--validate)
"""
import argparse
import json
import os
import sys

import yaml

from . import __version__

ENGINE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_engine")
SAFE, NEEDS_PERSON, NO_ANSWER, REJECTED = 0, 1, 2, 3


def _engine():
    if not os.path.isfile(os.path.join(ENGINE, "config_upgrade.py")):
        print("otelcol-upgrade: the engine is missing from this install (_engine/). "
              "Build it with tools/otelcol-upgrade/build.sh, or install a released package.",
              file=sys.stderr)
        sys.exit(NO_ANSWER)   # not 1: 1 means "needs a person", and this answered nothing
    if ENGINE not in sys.path:
        sys.path.insert(0, ENGINE)
    import config_upgrade  # noqa: E402
    import version_diff  # noqa: E402
    return config_upgrade, version_diff


def data_info():
    try:
        with open(os.path.join(ENGINE, "DATA.json")) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _norm(v):
    v = str(v or "").strip()
    return v[1:] if v[:1] in ("v", "V") else v


def _vkey(v):
    try:
        return tuple(int(x) for x in v.split("."))
    except ValueError:
        return (0,)


class _Bad(Exception):
    pass


def _resolve(vd, frm, to):
    have = sorted(vd.available_versions(), key=_vkey)
    if not have:
        raise _Bad("this install has no version data")
    frm, to = _norm(frm), _norm(to) or have[-1]
    for label, v in (("--from", frm), ("--to", to)):
        if v not in have:
            hint = ""
            if have and _vkey(v) < _vkey(have[0]):
                hint = (f" It is older than the oldest version this release covers ({have[0]}); "
                        f"a diff from {have[0]} would miss every change before it, so none is guessed.")
            raise _Bad(f"{label} {v}: no data for this version. Covered: {', '.join(have)}.{hint}")
    if _vkey(to) <= _vkey(frm):
        raise _Bad(f"--to {to} must be newer than --from {frm}")
    return frm, to


# --- output ---------------------------------------------------------------------------------------
_MARK = {"blocking": "✗", "warning": "!", "info": "i"}


def _verdict(rep, val):
    if val and not val["ok"]:
        return "REJECTED by the collector binary"
    return "OK" if rep["ok"] else "ACTION NEEDED"


def render_text(rep, val, cu, out_path):
    lines = [f"\nUpgrade {rep['from']} → {rep['to']}: {_verdict(rep, val)}\n"]
    if not rep["findings"]:
        lines.append("  No config changes needed.")
    for f in rep["findings"]:
        fixed = "  [fixed in the migrated config]" if f.get("fixed") else ""
        lines.append(f"  {_MARK[f['severity']]} {f['message']}{fixed}")
    if rep["manual"]:
        lines.append(f"\n{len(rep['manual'])} item(s) need a person — see ✗ above without [fixed].")
    for n in rep.get("notes", []):
        lines.append(f"\n  NOTE {n}")
    if val:
        what = "migrated config" if rep.get("changed") else "config"
        lines.append(f"\nReal binary ({val['against']}): {'loads' if val['ok'] else 'REJECTS'} the {what}.")
        if val.get("note"):
            lines.append(f"  ({val['note']})")
        if not val["ok"]:
            lines.append("  " + val["output"][-1500:].replace("\n", "\n  "))
    if rep.get("changed"):
        if out_path:
            lines.append(f"\nMigrated config written to {out_path}. Comments in the original are not carried over.")
        else:
            lines.append("\n--- migrated config (write it with --out FILE) ---\n")
            lines.append(cu.to_yaml(rep["migrated"]))
    return "\n".join(lines)


def render_markdown(rep, val, cu, out_path):
    md = [f"### Collector upgrade {rep['from']} → {rep['to']}: **{_verdict(rep, val)}**", ""]
    if rep["findings"]:
        md += ["| | Finding | Fixed |", "|---|---|---|"]
        for f in rep["findings"]:
            msg = f["message"].replace("|", "\\|")
            md.append(f"| {_MARK[f['severity']]} | {msg} | {'yes' if f.get('fixed') else ''} |")
    else:
        md.append("No config changes needed.")
    for n in rep.get("notes", []):
        md += ["", f"> **Note** {n}"]
    if val:
        md += ["", f"Real binary `{val['against']}`: **{'loads' if val['ok'] else 'rejects'}** the config."]
        if not val["ok"]:
            md += ["```", val["output"][-1500:], "```"]
    if rep.get("changed") and not out_path:
        md += ["", "<details><summary>Migrated config</summary>", "", "```yaml",
               cu.to_yaml(rep["migrated"]).rstrip(), "```", "</details>"]
    return "\n".join(md)


# --- commands -------------------------------------------------------------------------------------
def cmd_plan(a):
    cu, vd = _engine()
    try:
        frm, to = _resolve(vd, a.from_version, a.to_version)
    except _Bad as e:
        print(f"otelcol-upgrade: {e}", file=sys.stderr)
        return NO_ANSWER
    try:
        with open(a.config) as fh:
            text = fh.read()
        cfg = yaml.safe_load(text)
    except (OSError, yaml.YAMLError) as e:
        print(f"otelcol-upgrade: cannot read {a.config}: {e}", file=sys.stderr)
        return NO_ANSWER
    if not isinstance(cfg, dict):
        print(f"otelcol-upgrade: {a.config} is not a collector config (expected a YAML mapping)",
              file=sys.stderr)
        return NO_ANSWER

    rep = cu.upgrade_config(cfg, frm, to)
    # The engine returns migrated=None when nothing needed changing.
    rep["changed"] = rep["migrated"] is not None and rep["migrated"] != cfg
    rep["notes"] = _notes(cu, cfg, frm, to)
    final_text = cu.to_yaml(rep["migrated"]) if rep["changed"] else text

    val = None
    if a.validate:
        from . import binary
        against = a.binary or a.image or binary.DEFAULT_IMAGE.format(version=to)
        try:
            ok, out, note = binary.validate(final_text, to, binary=a.binary, image=a.image)
        except binary.Unavailable as e:
            # A check that could not run is never reported as a pass.
            print(f"otelcol-upgrade: --validate could not run: {e}", file=sys.stderr)
            return NO_ANSWER
        val = {"ok": ok, "output": out, "note": note, "against": against}

    if a.out and rep["changed"]:
        with open(a.out, "w") as fh:
            fh.write(final_text)

    if a.format == "json":
        doc = {k: rep[k] for k in ("from", "to", "ok", "changed", "findings", "manual", "notes")}
        doc["migrated"] = final_text if rep["changed"] else None
        doc["validation"] = val
        doc["data"] = data_info()
        print(json.dumps(doc, indent=2, default=str))
    elif a.format == "markdown":
        print(render_markdown(rep, val, cu, a.out))
    else:
        print(render_text(rep, val, cu, a.out))

    if val and not val["ok"]:
        return REJECTED
    return SAFE if rep["ok"] else NEEDS_PERSON


def _notes(cu, cfg, frm, to):
    """Behaviour notes (`notes:` in version-migrations.yaml) for every version in (frm, to] that
    concern a component type THIS config uses — what a config diff cannot show: state formats,
    metric types, rollback hazards. Scoped, because a report that lists every upstream change for
    every reader is the report nobody reads. Old and new spellings both match (filelog/file_log)."""
    used = {(sec, cu._squash(t)) for sec, refs in cu._defined(cfg).items() for t in refs.values()}
    out = []
    mig = cu._load_migrations()
    for v in sorted(mig, key=_vkey):
        if not (_vkey(frm) < _vkey(v) <= _vkey(to)):
            continue
        for n in (mig[v] or {}).get("notes") or []:
            sec, _, ctype = str(n.get("component", "")).partition("/")
            if (sec, cu._squash(ctype)) in used:
                out.append(f"[{v}] {n.get('component')}: {n.get('text', '').strip()}")
    return out


def cmd_versions(a):
    _, vd = _engine()
    have = sorted(vd.available_versions(), key=_vkey)
    info = data_info()
    if a.json:
        print(json.dumps({"versions": have, "data": info, "tool": __version__}, indent=2))
    else:
        print("Collector versions this release has data for:")
        for v in have:
            print(f"  {v}")
        if info:
            print(f"\nData built {info.get('built', '?')} from {info.get('source', '?')}.")
    return SAFE


def cmd_diff(a):
    _, vd = _engine()
    try:
        frm, to = _resolve(vd, a.from_version, a.to_version)
    except _Bad as e:
        print(f"otelcol-upgrade: {e}", file=sys.stderr)
        return NO_ANSWER
    d = vd.version_diff(frm, to)
    if a.json:
        print(json.dumps(d, indent=2, default=str))
    else:
        vd._print_report(d)
    return SAFE


def build_parser():
    p = argparse.ArgumentParser(
        prog="otelcol-upgrade",
        description="What upgrading an OpenTelemetry Collector does to your config — offline.",
        epilog="Exit codes: 0 safe, 1 needs a person, 2 could not answer, 3 rejected by the binary.")
    info = data_info()
    p.add_argument("--version", action="version",
                   version=f"otelcol-upgrade {__version__} (data {info.get('built', 'unbuilt')}, "
                           f"collector {', '.join(info.get('versions', [])) or '?'})")
    sub = p.add_subparsers(dest="cmd", required=True)

    pl = sub.add_parser("plan", help="what an upgrade does to a config, and the migrated config")
    pl.add_argument("config", help="your collector config (YAML)")
    pl.add_argument("--from", dest="from_version", required=True, help="the version you run now")
    pl.add_argument("--to", dest="to_version", default="", help="target version (default: newest covered)")
    pl.add_argument("--out", help="write the migrated config here (only written when something changed)")
    pl.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    pl.add_argument("--validate", action="store_true",
                    help="also load the result in the real target binary (docker, or --binary)")
    g = pl.add_mutually_exclusive_group()
    g.add_argument("--binary", help="a local collector binary to validate with (implies nothing else)")
    g.add_argument("--image", help="docker image to validate with (default: upstream contrib at --to)")
    pl.set_defaults(fn=cmd_plan)

    vs = sub.add_parser("versions", help="list the collector versions this release covers")
    vs.add_argument("--json", action="store_true")
    vs.set_defaults(fn=cmd_versions)

    df = sub.add_parser("diff", help="the component + parameter delta between two versions")
    df.add_argument("from_version")
    df.add_argument("to_version")
    df.add_argument("--json", action="store_true")
    df.set_defaults(fn=cmd_diff)
    return p


def main(argv=None):
    a = build_parser().parse_args(argv)
    if getattr(a, "binary", None) or getattr(a, "image", None):
        a.validate = True
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
