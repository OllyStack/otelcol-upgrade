#!/usr/bin/env python3
"""What an upgrade does to a RAW collector config — and the fixed config, where that can be derived.

`version_diff.py` says what changed between two releases. `upgrade_impact.py` and `migrate.py`
intersect that with a portal SELECTION. This module does the same for a config someone pasted: it
takes the YAML itself, so it works for anyone, and it knows exactly which parameters they SET (a
Selection only knows which it overrode).

The point is to move past "your config breaks on 0.157.0", which is where every other tool stops,
to "`signalfx` was removed and has no successor; `cumulativetodelta` is now `cumulative_to_delta`,
here is your config with that applied". A verdict tells you that you have a problem. This tells you
what the problem is and, usually, hands you the fix.

Three findings classes, and the split is deliberate — an upgrade report that cries wolf gets ignored:

  blocking  the target version will reject this: a component or a set parameter no longer exists,
            or a parameter you set changed type.
  warning   it still loads, but something you rely on moved: a component's stability regressed.
  info      a new parameter exists that you may want. Never actionable, never alarming.

Some migrations are not renames at all but a RESTRUCTURE a diff cannot even describe — the
`batch` processor's retirement moves its settings into every exporter's `sending_queue.batch`.
Those are declared as `rewrites:` in version-migrations.yaml and applied by name (`_REWRITES`).

Renames are the one thing a diff cannot prove — a removal plus an addition is not a rename. Two
sources, in order: the curated map (`version-migrations.yaml`, `config_types:`) and, failing that,
an inferred snake_case normalisation (`awscloudwatch` → `aws_cloudwatch`), which is inferred ONLY
when the two names are identical with separators removed. That single class is safe because it is
what upstream's normalisations look like; anything looser would invent a migration.

    python3 catalog/config_upgrade.py config.yaml 0.155.0 0.157.0
    from config_upgrade import upgrade_config
"""
import argparse
import copy
import json
import os
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import batching  # noqa: E402  (stdlib-only; ships in the standalone tool beside this file)
import version_diff as vd  # noqa: E402

SECTIONS = ("receivers", "processors", "exporters", "connectors", "extensions")
_MIGRATIONS = os.path.join(HERE, "version-migrations.yaml")


def _load_migrations():
    try:
        with open(_MIGRATIONS) as fh:
            return yaml.safe_load(fh) or {}
    except FileNotFoundError:
        return {}


def _squash(name):
    return str(name).replace("_", "").replace("-", "").lower()


def split_ref(ref):
    """'otlp/edge' -> ('otlp', '/edge'); 'otlp' -> ('otlp', '')."""
    s = str(ref)
    base, sep, suffix = s.partition("/")
    return base, (sep + suffix if sep else "")


def _vkey(v):
    return tuple(int(p) if p.isdigit() else -1 for p in str(v).split("."))


def _compose(chain, step):
    """a -> b then b -> c resolves a -> c (and b -> c)."""
    out = {old: step.get(new, new) for old, new in chain.items()}
    for old, new in step.items():
        out.setdefault(old, new)
    return out


def _entries(frm, to_version):
    """The migration entries an upgrade crosses: frm < v <= to, oldest first. With no `frm`, just
    the target's own entry. An upgrade crosses every release in between; reading only the target's
    entry dropped any rename declared at an intermediate version (0.157 -> 0.164 skipped 0.158-0.163)."""
    m = _load_migrations()
    if frm is None:
        return [m.get(str(to_version)) or {}]
    lo, hi = _vkey(frm), _vkey(to_version)
    return [m.get(v) or {} for v in sorted((k for k in m if lo < _vkey(k) <= hi), key=_vkey)]


def curated_renames(to_version, section, frm=None):
    """Hand-authored config-TYPE renames for `to_version`, from version-migrations.yaml.

    Deliberately a different key from the `components:` map that migrate.py uses: that one is keyed
    by portal Selection ids, and the two disagree on purpose (see the comment in that file about
    awscloudwatch). Conflating them would re-key a Selection to a curated entry that doesn't exist.
    """
    out = {}
    for e in _entries(frm, to_version):
        out = _compose(out, (e.get("config_types") or {}).get(section) or {})
    return out


def infer_renames(removed, added):
    """{old: new} for pairs that are the same name with separators removed.

    The only rename a diff can justify on its own. `awscloudwatch` → `aws_cloudwatch` is upstream
    normalising a type name; `signalfx` → anything is a guess, and guessing here would hand someone
    a config that is wrong in a new way.
    """
    by_squash = {}
    for a in added:
        by_squash.setdefault(_squash(a), []).append(a)
    out = {}
    for r in removed:
        cands = by_squash.get(_squash(r)) or []
        if len(cands) == 1 and cands[0] != r:
            out[r] = cands[0]
    return out


def renames_for(to_version, section, removed, added, frm=None):
    """Curated first, inferred second — a human's explicit call always wins."""
    inferred = infer_renames(removed, added)
    inferred.update(curated_renames(to_version, section, frm))       # curated overrides
    return {k: v for k, v in inferred.items() if k in set(removed)}


def legacy_types(section):
    """Hand-authored fates of component types that left the collector BEFORE the oldest version we
    hold a snapshot for (`legacy:` in version-migrations.yaml). A diff of two snapshots cannot see
    these at all — the type is absent from both sides — which is how a config using the long-removed
    `logging` exporter was told its upgrade was safe."""
    return ((_load_migrations().get("legacy") or {}).get(section)) or {}


def known_types(snap, section):
    """Every type name a version LOADS for a section: the components report plus the keys of the
    harvested defaults, which carry the still-registered deprecated aliases (`otlp`, `hostmetrics`,
    `k8sattributes`). Checking the report alone would reject most configs in existence."""
    return set((snap.get("components") or {}).get(section) or {}) | \
        set((snap.get("defaults") or {}).get(section) or {})


def _free_ref(block, new_type, ref):
    """The ref a legacy rename lands on. `logging` beside an existing `debug` must not overwrite
    it, so the old name becomes the instance: `debug/logging`."""
    want = new_type + split_ref(ref)[1]
    if not isinstance(block, dict) or want not in block:
        return want
    return f"{new_type}/{str(ref).replace('/', '_')}"


def _absent_from_target(config, migrated, sec, ref, ctype, frm, to, known, findings, applied, manual):
    """A component the target version does not load, that the version diff did NOT report as
    removed — so it was already missing at `frm`. Renamed where that can be justified, otherwise
    blocking with whatever we know about where it went."""
    # 1. Same name, different separators: a spelling of a type the target has (`tailsampling`).
    new = infer_renames([ctype], sorted(known)).get(ctype)
    legacy = legacy_types(sec).get(ctype) or {}
    how = f"{sec[:-1]} '{ctype}' is called '{new}' in {to}."
    if not new and legacy.get("replacement") in known:
        new = legacy["replacement"]
        how = (f"{sec[:-1]} '{ctype}' was removed from the collector before {frm}; '{new}' "
               f"replaces it. {legacy.get('text') or ''}").strip()
    if new:
        new_ref = _free_ref(migrated.get(sec), new, ref)
        _rename_component(migrated, sec, ref, ctype, new, new_ref=new_ref)
        conf = migrated[sec].get(new_ref)
        if isinstance(conf, dict):
            for old_path, new_path in (legacy.get("params") or {}).items():
                _move_param(conf, old_path, new_path)
            for path, mapping in (legacy.get("values") or {}).items():
                parent, key = _walk_to_parent(conf, path)
                if parent is not None and str(parent[key]) in mapping:
                    parent[key] = mapping[str(parent[key])]
        applied.append({"kind": "component-renamed", "section": sec, "from": ref, "to": new_ref})
        findings.append(_finding("blocking", "component-renamed", how, section=sec, ref=ref,
                                 type=ctype, replacement=new, fixed=True))
        return
    hint = legacy.get("text") or (
        "It may have been removed in an earlier release, belong to a different distribution, "
        "or be misspelled.")
    manual.append({"kind": "component-unknown", "section": sec, "ref": ref, "type": ctype})
    findings.append(_finding(
        "blocking", "component-unknown",
        f"{sec[:-1]} '{ctype}' does not exist in OpenTelemetry Collector Contrib {to} (nor in "
        f"{frm}) — the collector will not start with it. {hint}",
        section=sec, ref=ref, type=ctype, fixed=False))


def _defined(config):
    """{section: {ref: type}} for every component the config declares."""
    out = {}
    for sec in SECTIONS:
        blk = config.get(sec)
        out[sec] = {str(r): split_ref(r)[0] for r in blk} if isinstance(blk, dict) else {}
    return out


def _set_paths(conf):
    """Dot-paths the user actually SET on one component (leaf values only), like version_diff's
    flatten so the two can be compared path for path."""
    return set(vd._flatten(conf)) if isinstance(conf, dict) else set()


def _finding(severity, kind, message, **kw):
    f = {"severity": severity, "kind": kind, "message": message}
    f.update({k: v for k, v in kw.items() if v not in (None, "", [], {})})
    return f


# A stability move that is worth telling someone about: towards less support, not more.
_RANK = {"unmaintained": 0, "deprecated": 0, "development": 1, "alpha": 2, "beta": 3, "stable": 4}


def upgrade_config(config, frm, to, diff=None):
    """Findings + a migrated config for `config` going from `frm` to `to`.

    Returns {from, to, findings, migrated, applied, manual, ok}. `ok` is True when nothing blocking
    remains AFTER migration — i.e. "this upgrade is safe, possibly with the config below".
    Raises FileNotFoundError when either version has no snapshot.
    """
    diff = diff or vd.version_diff(frm, to)
    migrated = copy.deepcopy(config) if isinstance(config, dict) else {}
    findings, applied, manual = [], [], []
    defined = _defined(config if isinstance(config, dict) else {})
    to_snap = vd.load_snapshot(to)
    rewritten = _apply_rewrites(migrated, frm, to, to_snap, findings, applied)

    for sec in SECTIONS:
        cdiff = diff["components"].get(sec) or {}
        removed = set(cdiff.get("removed") or [])
        added = list(cdiff.get("added") or [])
        stability = {s["id"]: s for s in (cdiff.get("stability_changed") or [])}
        rename = renames_for(to, sec, sorted(removed), added, frm)
        pdiff = diff["params"].get(sec) or {}
        known = known_types(to_snap, sec)

        for ref, ctype in defined[sec].items():
            if (sec, ref) in rewritten:
                continue                    # a curated rewrite already took this component out
            # --- the component itself ---------------------------------------------------------
            if ctype in removed:
                new = rename.get(ctype)
                # Gone from `components` is not the same as gone from the binary. Upstream's
                # snake_case renames (contrib #45339) keep the old type registered as a deprecated
                # alias, and the harvested defaults carry it — so `known` says whether the target
                # still LOADS this name. If it does, the collector starts: that is a deprecation to
                # act on, not a break, and calling it "blocking" told people an upgrade would fail
                # when the real binary accepts the config. The rename is still applied.
                alias = ctype in known
                if new:
                    _rename_component(migrated, sec, ref, ctype, new)
                    applied.append({"kind": "component-renamed", "section": sec, "from": ref,
                                    "to": new + split_ref(ref)[1]})
                    findings.append(_finding(
                        "warning" if alias else "blocking", "component-renamed",
                        f"{sec[:-1]} '{ctype}' is called '{new}' in {to}."
                        + (f" {to} still loads the old name as a deprecated alias, so this does "
                           "not stop the upgrade — rename it before the alias is removed."
                           if alias else ""),
                        section=sec, ref=ref, type=ctype, replacement=new, fixed=True,
                        deprecated_alias=alias or None))
                elif alias:
                    findings.append(_finding(
                        "warning", "component-deprecated",
                        f"{sec[:-1]} '{ctype}' is no longer listed by {to}, which still loads it "
                        "as a deprecated name. This does not stop the upgrade, but expect it to "
                        "be removed in a later release.",
                        section=sec, ref=ref, type=ctype, fixed=False, deprecated_alias=True))
                else:
                    manual.append({"kind": "component-removed", "section": sec, "ref": ref,
                                   "type": ctype})
                    findings.append(_finding(
                        "blocking", "component-removed",
                        f"{sec[:-1]} '{ctype}' does not exist in {to}, and has no rename we can "
                        "apply — you have to choose a replacement.",
                        section=sec, ref=ref, type=ctype, fixed=False))
                continue

            if ctype not in known:
                _absent_from_target(config, migrated, sec, ref, ctype, frm, to, known,
                                    findings, applied, manual)
                continue

            st = stability.get(ctype)
            if st and _RANK.get(st["to"], 9) < _RANK.get(st["from"], 9):
                findings.append(_finding(
                    "warning", "stability-regressed",
                    f"{sec[:-1]} '{ctype}' moved from {st['from']} to {st['to']} in {to}.",
                    section=sec, ref=ref, type=ctype, fixed=False))

            # --- parameters the user SET ------------------------------------------------------
            p = pdiff.get(ctype) or {}
            if not p:
                continue
            conf = (config.get(sec) or {}).get(ref)
            set_paths = _set_paths(conf)
            param_rename = _param_renames(to, ctype, frm)

            for path in vd.removed_hits(p.get("removed"), set_paths):
                new_path = param_rename.get(path)
                if new_path:
                    _move_param(migrated[sec][ref], path, new_path)
                    applied.append({"kind": "param-renamed", "section": sec, "ref": ref,
                                    "from": path, "to": new_path})
                    findings.append(_finding(
                        "blocking", "param-renamed",
                        f"'{ref}': field '{path}' is called '{new_path}' in {to}.",
                        section=sec, ref=ref, type=ctype, path=path, replacement=new_path, fixed=True))
                elif path not in set_paths:
                    # A removed BLOCK the user configured (they set fields beneath it). Dropping it
                    # makes the config load, but discards what they configured — kafka's
                    # auth.plain_text went with its credentials and left the exporter connecting
                    # unauthenticated while the report said "OK". Dropped so the config loads, but
                    # NOT fixed: someone must configure its replacement.
                    _drop_param(migrated[sec][ref], path)
                    applied.append({"kind": "param-dropped", "section": sec, "ref": ref, "path": path})
                    manual.append({"kind": "block-removed", "section": sec, "ref": ref, "path": path})
                    findings.append(_finding(
                        "blocking", "block-removed",
                        f"'{ref}': the '{path}' block you configured no longer exists in {to}. It was "
                        "removed so the config loads, but what it did is gone — configure its "
                        "replacement before rolling out.",
                        section=sec, ref=ref, type=ctype, path=path, fixed=False))
                else:
                    _drop_param(migrated[sec][ref], path)
                    applied.append({"kind": "param-dropped", "section": sec, "ref": ref, "path": path})
                    findings.append(_finding(
                        "blocking", "param-removed",
                        f"'{ref}': field '{path}' no longer exists in {to} — removed from the "
                        "migrated config.",
                        section=sec, ref=ref, type=ctype, path=path, fixed=True))

            for ch in p.get("changed") or []:
                if ch["path"] not in set_paths or not ch.get("type_change"):
                    continue
                manual.append({"kind": "param-type-changed", "section": sec, "ref": ref,
                               "path": ch["path"], "from": ch["from"], "to": ch["to"]})
                findings.append(_finding(
                    "blocking", "param-type-changed",
                    f"'{ref}': field '{ch['path']}' changed type in {to} "
                    f"({_t(ch['from'])} → {_t(ch['to'])}) — check the value you set.",
                    section=sec, ref=ref, type=ctype, path=ch["path"], fixed=False))

            new_params = [x for x in (p.get("added") or []) if x not in set_paths]
            if new_params:
                findings.append(_finding(
                    "info", "params-added",
                    f"'{ref}': {len(new_params)} new field(s) available in {to}.",
                    section=sec, ref=ref, type=ctype, paths=new_params[:12], fixed=False))

    _check_pipeline_refs(migrated, findings, to_snap)
    blocking_left = [f for f in findings if f["severity"] == "blocking" and not f.get("fixed")]
    return {
        "from": frm, "to": to,
        "findings": _ordered(findings),
        "applied": applied,
        "manual": manual,
        "migrated": migrated if applied else None,      # only offer a config we actually changed
        "ok": not blocking_left,
    }


def _t(v):
    return vd._type_of(v)


def _rewrite_exporter_batching(migrated, to, to_snap, findings, applied):
    """The `batch` processor's retirement (deprecated now; exporter batching planned on by default in
    0.171.0; removal planned for 0.177.0): move each pipeline's batching into its exporters. Rules:
    catalog/batching.py.

    Both versions are upstream's PLAN (opentelemetry.io/blog/2026/collector-batching-migration), not
    releases that exist yet, so the messages below say "planned" — a reader who is told the processor
    "is removed in 0.177.0" will reasonably believe it already has been.
    Returns the (section, ref) pairs it removed, so the component loop does not ALSO report them."""
    procs = migrated.get("processors") if isinstance(migrated.get("processors"), dict) else {}
    before = {ref for ref in procs if batching.is_legacy_batch(ref)}
    if not before:
        return set()

    def batched_pipelines():
        pipes = (migrated.get("service") or {}).get("pipelines") or {}
        return {n for n, p in pipes.items() if isinstance(p, dict)
                and any(batching.is_legacy_batch(x) for x in p.get("processors") or [])}

    had = batched_pipelines()
    exporters_defaults = (to_snap.get("defaults") or {}).get("exporters") or {}
    kept = batching.migrate_config(migrated, exporters_defaults)
    after = {ref for ref in (migrated.get("processors") or {}) if batching.is_legacy_batch(ref)}
    moved = sorted(had - batched_pipelines())
    for name in moved:
        applied.append({"kind": "batching-moved", "section": "service.pipelines", "from": name,
                        "to": "exporters.<each>.sending_queue.batch"})
    if moved:
        findings.append(_finding(
            "warning", "batching-moved",
            f"the `batch` processor is deprecated upstream (removal planned for 0.177.0) and batches "
            f"TWICE once exporters batch by default (planned for 0.171.0). Pipeline(s) {', '.join(moved)} now batch in their "
            "exporters' sending_queue.batch with the processor's own settings, and each queue counts "
            "items so it holds what it held before.",
            section="processors", type="batch", pipelines=moved, fixed=True))
    for note in kept:
        findings.append(_finding(
            "warning", "batching-kept",
            f"{note} — it still loads, but the `batch` processor is deprecated and its removal is "
            f"planned for 0.177.0; give that "
            "pipeline an exporter with a sending_queue, or move it to the `queue_batch` processor.",
            section="processors", type="batch", fixed=False))
    return {("processors", ref) for ref in before - after}


# Curated restructures, by the name version-migrations.yaml declares them under `rewrites:`.
_REWRITES = {"exporter_batching": _rewrite_exporter_batching}


def _apply_rewrites(migrated, frm, to, to_snap, findings, applied):
    """Run every `rewrites:` entry the upgrade crosses (once each, oldest first). Returns the
    (section, ref) pairs they removed."""
    if not isinstance(migrated, dict):
        return set()
    done, removed = set(), set()
    for e in _entries(frm, to):
        for name in e.get("rewrites") or []:
            if name in done or name not in _REWRITES:
                continue
            done.add(name)
            removed |= _REWRITES[name](migrated, to, to_snap, findings, applied)
    return removed


_SEVERITY_ORDER = {"blocking": 0, "warning": 1, "info": 2}


def _ordered(findings):
    return sorted(findings, key=lambda f: (_SEVERITY_ORDER.get(f["severity"], 9), f.get("kind", "")))


def _param_renames(to_version, ctype, frm=None):
    out = {}
    for e in _entries(frm, to_version):
        out = _compose(out, (e.get("params") or {}).get(ctype) or {})
    return out


def _rename_component(config, section, ref, old_type, new_type, new_ref=None):
    """Re-key a component AND every pipeline/extension reference to it, preserving `/instance`."""
    new_ref = new_ref or new_type + split_ref(ref)[1]
    blk = config.get(section)
    if isinstance(blk, dict) and ref in blk:
        # Rebuild to keep declaration order — a diff of the migrated config should read as a rename,
        # not as a delete plus an append at the bottom.
        config[section] = {(new_ref if k == ref else k): v for k, v in blk.items()}
    svc = config.get("service")
    if not isinstance(svc, dict):
        return
    if isinstance(svc.get("extensions"), list):
        svc["extensions"] = [new_ref if x == ref else x for x in svc["extensions"]]
    pipes = svc.get("pipelines")
    if isinstance(pipes, dict):
        for pipe in pipes.values():
            if not isinstance(pipe, dict):
                continue
            for role in ("receivers", "processors", "exporters"):
                if isinstance(pipe.get(role), list):
                    pipe[role] = [new_ref if x == ref else x for x in pipe[role]]


def _walk_to_parent(conf, path):
    """(parent_dict, last_key) for a dot-path, or (None, None) if the path isn't there."""
    parts = path.split(".")
    cur = conf
    for k in parts[:-1]:
        if not isinstance(cur, dict) or k not in cur:
            return None, None
        cur = cur[k]
    return (cur, parts[-1]) if isinstance(cur, dict) and parts[-1] in cur else (None, None)


def _drop_param(conf, path):
    parent, key = _walk_to_parent(conf, path)
    if parent is not None:
        parent.pop(key, None)


def _move_param(conf, path, new_path):
    parent, key = _walk_to_parent(conf, path)
    if parent is None:
        return
    value = parent.pop(key)
    cur = conf
    parts = new_path.split(".")
    for k in parts[:-1]:
        nxt = cur.get(k)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[k] = nxt
        cur = nxt
    cur[parts[-1]] = value


def _check_pipeline_refs(config, findings, to_snap):
    """After migration, every pipeline reference must still resolve. A rename that updated the
    declaration but missed a reference produces a config that is broken in a NEW way — the one
    outcome a migration tool must never have."""
    defined = _defined(config)
    svc = config.get("service")
    pipes = (svc or {}).get("pipelines") if isinstance(svc, dict) else None
    if not isinstance(pipes, dict):
        return
    sources = {"receivers": ("receivers", "connectors"), "processors": ("processors",),
               "exporters": ("exporters", "connectors")}
    for pname, pipe in pipes.items():
        if not isinstance(pipe, dict):
            continue
        for role, secs in sources.items():
            for ref in (pipe.get(role) or []):
                if not any(str(ref) in defined[s] for s in secs):
                    findings.append(_finding(
                        "blocking", "dangling-reference",
                        f"After migration, pipeline '{pname}' still references '{ref}', which is "
                        "not defined. This is a bug in the migration — please report it.",
                        section=role, ref=str(ref), fixed=False))


def to_yaml(config):
    return yaml.safe_dump(config, sort_keys=False, default_flow_style=False)


def _print(rep):
    print(f"\nUpgrade {rep['from']} → {rep['to']}: {'OK' if rep['ok'] else 'ACTION NEEDED'}\n")
    for f in rep["findings"]:
        mark = {"blocking": "✗", "warning": "!", "info": "i"}[f["severity"]]
        fixed = "  [fixed in the migrated config]" if f.get("fixed") else ""
        print(f"  {mark} {f['message']}{fixed}")
    if rep["manual"]:
        print(f"\n{len(rep['manual'])} item(s) need a human decision.")
    if rep["migrated"]:
        print("\n--- migrated config ---\n")
        print(to_yaml(rep["migrated"]))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("config")
    ap.add_argument("from_version")
    ap.add_argument("to_version")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", help="write the migrated config here")
    a = ap.parse_args(argv)
    cfg = yaml.safe_load(open(a.config)) or {}
    rep = upgrade_config(cfg, a.from_version, a.to_version)
    if a.out and rep["migrated"]:
        with open(a.out, "w") as fh:
            fh.write(to_yaml(rep["migrated"]))
    print(json.dumps(rep, indent=2, default=str)) if a.json else _print(rep)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
