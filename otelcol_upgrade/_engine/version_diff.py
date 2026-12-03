#!/usr/bin/env python3
"""Collector version diff — the delta between two snapshotted catalog versions (catalog/versions/<v>/).

The spine of the client upgrade assistant: given two versions it reports, per section,
  COMPONENTS: added / removed / stability-changed
  PARAMS:     per component present in both — added / removed / changed (with type-change flag)
from the harvested defaults (so this surfaces config-field changes no vendor exposes today).

Snapshots are written by snapshot_versions.py on each version bump. Phase 2 (upgrade_impact) will
intersect this delta with a client's Selection to show exactly what THEIR pipeline needs.

    python3 catalog/version_diff.py 0.155.0 0.156.0     # human report
    from version_diff import version_diff                # structured delta (dict)
"""
import functools
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
VERSIONS = os.path.join(HERE, "versions")
SECTIONS = ("receivers", "processors", "exporters", "connectors", "extensions")


def available_versions():
    if not os.path.isdir(VERSIONS):
        return []
    return sorted(d for d in os.listdir(VERSIONS) if os.path.isdir(os.path.join(VERSIONS, d)))


def version_key(v):
    """'0.164.0' / 'v0.99' -> (0, 164, 0) for ordering, or None when it is not a version number.
    String order is wrong the moment a minor crosses a digit boundary ('0.99.0' > '0.164.0')."""
    m = re.match(r"^v?(\d+)\.(\d+)(?:\.(\d+))?", str(v or "").strip())
    return tuple(int(x or 0) for x in m.groups()) if m else None


def baseline_for(requested, to, available, fallback=None):
    """Which snapshot an upgrade from `requested` to `to` is diffed FROM, and what that diff covers.

    The honest answer when we hold no snapshot for the version a fleet runs. The upgrade assistant
    used to substitute one silently — the portal's own active version first — so a fleet on a
    release we had stopped snapshotting was diffed from the TARGET to the target, shown "no impact",
    and reported by the audit as already current. A substitute is fine; an unannounced one is not.

    Returns {requested, used, coverage}:
      exact     we hold `requested`. The diff is the upgrade.
      superset  no data for `requested`; `used` is the nearest version we hold on the FAR side of
                it from `to` (older, for an upgrade). The diff contains everything this move does,
                plus changes the fleet has already been through — it over-reports, never under.
      partial   nothing held on the far side; `used` is the nearest we do hold, and whatever
                changed between `requested` and `used` is NOT in the diff.
      none      the only data on hand is the target itself: there is nothing to compare.
      unknown   `requested` is not a version number (a release label), so it cannot be placed.
                `used` is `fallback` if we hold it, else the oldest we hold.
    """
    avail = [v for v in (available or []) if version_key(v)]
    out = {"requested": requested or None, "used": None, "coverage": "none"}
    if not avail:
        return out
    if requested in avail:
        return {**out, "used": requested, "coverage": "exact"}
    rk, tk = version_key(requested), version_key(to)
    if rk is None or tk is None:
        used = fallback if fallback in avail else min(avail, key=version_key)
        return {**out, "used": used, "coverage": "none" if used == to else "unknown"}
    upgrade = rk < tk
    far = [v for v in avail if (version_key(v) < rk if upgrade else version_key(v) > rk)]
    if far:
        used = (max if upgrade else min)(far, key=version_key)
        return {**out, "used": used, "coverage": "superset"}
    used = (min if upgrade else max)(avail, key=version_key)
    return {**out, "used": used, "coverage": "none" if used == to else "partial"}


def _index(doc):
    """{section: [{id, ...}]}  ->  {section: {id: entry}}."""
    out = {}
    for sec, items in (doc or {}).items():
        out[sec] = {e["id"]: e for e in (items or []) if isinstance(e, dict) and e.get("id")}
    return out


# The C YAML parser where the platform has it (PyYAML built against libyaml), else the pure-Python one.
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_snapshot(ver):
    """{'components': {sec:{id:entry}}, 'defaults': {sec:{id:config}}} for a snapshotted version.

    CACHED, and the result is SHARED — callers must treat it as read-only (none writes to it today).
    Re-parsing two ~0.5 MB YAML files on every call was 99.5% of an upgrade report's time: three loads
    per /api/v1/upgrade, 5-6 s on the production host, for data that changes only on deploy. Keyed on
    the files' mtimes too, so a snapshot regenerated in place (snapshot_versions.py, a test) is re-read."""
    base = os.path.join(VERSIONS, ver)
    if not os.path.isdir(base):
        raise FileNotFoundError(f"no snapshot for version {ver} (have: {available_versions()})")
    stamp = tuple(os.path.getmtime(os.path.join(base, f)) for f in ("components.yaml", "defaults.yaml"))
    return _load_snapshot(base, stamp)


@functools.lru_cache(maxsize=16)
def _load_snapshot(base, _stamp):
    with open(os.path.join(base, "components.yaml")) as fh:
        comp = _index(yaml.load(fh, Loader=_YAML_LOADER))
    with open(os.path.join(base, "defaults.yaml")) as fh:
        raw = _index(yaml.load(fh, Loader=_YAML_LOADER))
    defaults = {sec: {cid: (e.get("config") or {}) for cid, e in items.items()}
                for sec, items in raw.items()}
    return {"components": comp, "defaults": defaults}


def _type_of(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "string"
    if isinstance(v, list):
        return "list"
    if isinstance(v, dict):
        return "map"
    return "null"


def _flatten(d, prefix=""):
    """Flatten a config dict to {dot.path: leaf}; lists + scalars are leaves (so a list change is
    reported at its path rather than exploding per index)."""
    out = {}
    if isinstance(d, dict):
        for k, v in d.items():
            p = f"{prefix}{k}"
            if isinstance(v, dict) and v:
                out.update(_flatten(v, p + "."))
            else:
                out[p] = v
    return out


def removed_hits(removed, set_paths):
    """The removed params a config actually depends on: each removed path the user set, OR set
    anything beneath.

    A default config holds an optional sub-struct as a `null` leaf (`auth.plain_text: null`), so the
    diff reports the removal at THAT path, while a user who configured it set `auth.plain_text.username`.
    An exact-path match never meets the two: the kafka exporter's plain_text auth (removed v0.160.0)
    was reported as a clean upgrade and kept in the "migrated" config, which the real binary rejects
    with `'auth' has invalid keys: plain_text`. Same shape for every optional block — tls, sasl, ...
    The REMOVED path is returned (not the leaves), so a drop takes the whole subtree."""
    set_paths = set(set_paths)
    return sorted(r for r in set(removed or [])
                  if r in set_paths or any(p.startswith(r + ".") for p in set_paths))


# --- settings a release accepts although its default no longer prints them -------------------------
# The READER lives here, not in default_omits.py (which measures and writes the file), because this
# module is also shipped in the standalone otelcol-upgrade tool: standard library + PyYAML only.
OMITS = os.path.join(HERE, "default-omits.yaml")
_OMITS_CACHE = {}


def load_omits(path=None):
    """catalog/default-omits.yaml as {"measured": [...], "accepted": {...}, "refused": {...}}.
    No file (a checkout from before it, a tool built without it) is "nothing measured"."""
    path = path or OMITS
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return {"measured": [], "accepted": {}, "refused": {}}
    hit = _OMITS_CACHE.get(path)
    if hit and hit[0] == stamp:
        return hit[1]
    with open(path) as fh:
        doc = yaml.load(fh, Loader=_YAML_LOADER) or {}
    doc = {"measured": [str(v) for v in doc.get("measured") or []],
           "accepted": doc.get("accepted") or {}, "refused": doc.get("refused") or {}}
    _OMITS_CACHE[path] = (stamp, doc)
    return doc


def _squash(t):
    return str(t).replace("_", "").replace("-", "").lower()


def omitted(part, section, ctype, version, data=None):
    """The settings recorded under `part` ("accepted" | "refused") for this component on `version`.
    Empty for a release that was not measured."""
    by = (data if data is not None else load_omits())[part]
    hit = by.get(f"{section}/{ctype}")
    if hit is None:
        # The same type under another spelling (a design on a deprecated alias, a renamed type).
        sq = _squash(ctype)
        hit = next((v for k, v in sorted(by.items())
                    if k.startswith(section + "/") and _squash(k.split("/", 1)[1]) == sq), None)
    return set((hit or {}).get(str(version)) or [])


def version_diff(frm, to):
    """Structured delta between two snapshotted versions. See module docstring."""
    a, b = load_snapshot(frm), load_snapshot(to)
    omits = load_omits()
    out = {"from": frm, "to": to, "components": {}, "params": {}}

    for sec in SECTIONS:
        ca, cb = a["components"].get(sec, {}), b["components"].get(sec, {})
        added = sorted(set(cb) - set(ca))
        removed = sorted(set(ca) - set(cb))
        stab = [{"id": cid, "from": ca[cid].get("stability"), "to": cb[cid].get("stability")}
                for cid in sorted(set(ca) & set(cb))
                if ca[cid].get("stability") != cb[cid].get("stability")]
        if added or removed or stab:
            out["components"][sec] = {"added": added, "removed": removed, "stability_changed": stab}

    for sec in SECTIONS:
        da, db = a["defaults"].get(sec, {}), b["defaults"].get(sec, {})
        for cid in sorted(set(da) & set(db)):       # component-level add/remove already covered above
            fa, fb = _flatten(da[cid]), _flatten(db[cid])
            p_added = sorted(set(fb) - set(fa))
            p_removed = sorted(set(fa) - set(fb))
            # Gone from the default is not gone from the collector: from 0.166.0 a default config
            # omits empty values, and `sending_queue.storage` left 34 exporters' defaults in one
            # release while the binary still accepts it. What the target's own binary was measured
            # to accept (default_omits.py) is `unlisted`, never `removed` — `removed` is what
            # upgrade_impact calls blocking and migrate.py takes out of a design.
            kept = omitted("accepted", sec, cid, to, omits)
            unlisted = [p for p in p_removed if p in kept]
            p_removed = [p for p in p_removed if p not in kept]
            changed = [{"path": p, "from": fa[p], "to": fb[p],
                        "type_change": _type_of(fa[p]) != _type_of(fb[p])}
                       for p in sorted(set(fa) & set(fb)) if fa[p] != fb[p]]
            if p_added or p_removed or changed or unlisted:
                entry = {"added": p_added, "removed": p_removed, "changed": changed}
                if unlisted:
                    entry["unlisted"] = unlisted
                out["params"].setdefault(sec, {})[cid] = entry
    return out


def _print_report(d):
    frm, to = d["from"], d["to"]
    print(f"\nCollector catalog diff  {frm} → {to}\n")
    comp = d["components"]
    if not comp:
        print("Components: no additions, removals, or stability changes.")
    for sec in SECTIONS:
        c = comp.get(sec)
        if not c:
            continue
        print(f"Components · {sec}:")
        for cid in c["added"]:
            print(f"  + {cid} (new)")
        for cid in c["removed"]:
            print(f"  - {cid} (REMOVED — configs using it must migrate)")
        for s in c["stability_changed"]:
            print(f"  ~ {cid if False else s['id']}: stability {s['from']} → {s['to']}")
    params = d["params"]
    total = sum(len(v) for v in params.values())
    print(f"\nParam changes: {total} component(s) with config-field changes"
          + ("." if not total else ":"))
    for sec in SECTIONS:
        for cid, p in sorted(params.get(sec, {}).items()):
            bits = []
            if p["added"]:
                bits.append(f"+{len(p['added'])}")
            if p["removed"]:
                bits.append(f"-{len(p['removed'])}")
            if p["changed"]:
                bits.append(f"~{len(p['changed'])}")
            if p.get("unlisted"):
                bits.append(f"={len(p['unlisted'])}")
            print(f"  {sec}/{cid}  ({', '.join(bits)})")
            for path in p["removed"]:
                print(f"      - {path}  (removed/deprecated)")
            for path in p.get("unlisted") or []:
                print(f"      = {path}  (no longer in the default config; still accepted)")
            for path in p["added"]:
                print(f"      + {path}  (new)")
            for ch in p["changed"]:
                tc = "  [TYPE CHANGE]" if ch["type_change"] else ""
                print(f"      ~ {ch['path']}: {ch['from']!r} → {ch['to']!r}{tc}")
    print()


def main(argv):
    if len(argv) != 2:
        print(f"usage: version_diff.py <from> <to>   (snapshots: {available_versions()})")
        sys.exit(2)
    try:
        _print_report(version_diff(argv[0], argv[1]))
    except FileNotFoundError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main(sys.argv[1:])
