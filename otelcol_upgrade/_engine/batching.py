#!/usr/bin/env python3
"""Exporter-level batching — the replacement for the deprecated `batch` processor.

Upstream is retiring the `batch` processor (https://opentelemetry.io/blog/2026/collector-batching-migration/):

  * deprecation warnings start in an upcoming release;
  * v0.171.0 (planned, Feb 2027) turns exporter-level batching ON by default in most exporters, so a pipeline
    that still carries `batch` batches twice (and the collector warns about it);
  * v0.177.0 (planned, May 2027) removes `batch` from core and every distribution — a config naming it no
    longer loads, and an OCB manifest listing it no longer builds.

Batching moves INTO the exporter, under `sending_queue.batch`. That is strictly better for us: one
queue instead of two, errors and backpressure reach the sender, and — the one that matters most for
the agent — data is no longer held in a memory-only buffer IN FRONT of a disk-backed queue, where a
crash lost it however durable the queue behind it was.

This module is the single definition of how we do that, shared by:

  build.py           every config the engine renders goes through `migrate_config` last
  config_upgrade.py  a pasted config upgraded across 0.171.0 gets the same rewrite (otelcol-upgrade)
  test_pipeline_policy.py / policy/collector.rego
                     the gate: data must leave every pipeline batched, by a processor or the exporter

Stdlib only: config_upgrade.py ships in the standalone otelcol-upgrade package, whose build refuses
any import outside its allowlist (tools/otelcol-upgrade/build.sh).

The rules, per pipeline that carries a `batch` processor:

  1. Every real exporter in it (connectors are pipeline glue, not destinations) must be able to batch
     itself: its default config has an exporterhelper `sending_queue` with a `batch` field. One that
     cannot (prometheusremotewrite, awsemf, file, debug, ...) keeps the processor for that whole
     pipeline — a fallback that holds until upstream's `queue_batch` processor reaches our window.
  2. An exporter that already batches by default keeps ITS tuning — overwriting it with our 8192-item
     settings would break the ones sized for an API limit (sumologic caps at 2048). One that does so in
     every release we support (NATIVE_BATCHING) gets `batch: {}`, which merges onto that default; one
     that only started in a recent release (sumologic, awscloudwatchlogs: 0.163+) gets its default
     sizes written out, so an older collector batches the same way instead of reading `{}` as zeros.
  3. Any other exporter gets the processor's own settings carried over — send_batch_size -> min_size,
     send_batch_max_size -> max_size, timeout -> flush_timeout, metadata_keys -> partition — so
     removing the processor does not change batch shape (our timeout is 5s; upstream's default 200ms).
  4. Its queue is re-expressed in ITEMS. With the processor in front, each queued request was a full
     batch; without it, each is a raw client request, so the same `queue_size: 1000` (requests) would
     hold a fraction of the data and overflow during the very outage it exists to absorb. We keep the
     nominal capacity: queue_size(requests) x min_size items. A sizer the config already chose is left
     alone.
  5. The loadbalancing exporter batches per backend, under protocol.otlp.sending_queue — its
     top-level queue does not exist before 0.164, and per-backend batches never mix trace IDs.
  6. Unless that per-backend queue is switched OFF and the exporter has a queue of its own (the
     engine's re-routing shape for logs and metrics: build._lb_exporter(reroute=True)). Then it
     batches there, before the split, like any other exporter. Loaded on 0.157.0 and 0.165.0.
"""
import copy

# The legacy processor, and its in-pipeline successor (not yet in a release we support).
LEGACY = "batch"
SUCCESSOR = "queue_batch"

# Exporters that batch by DEFAULT in every release of our window. Kept in step with the harvested
# defaults by catalog/test_batching.py, and mirrored in policy/collector.rego (`native_batching`).
NATIVE_BATCHING = frozenset({"elasticsearch", "otelarrow"})

_LB_TYPES = ("loadbalancing", "load_balancing")
_DEFAULT_QUEUE_REQUESTS = 1000      # exporterhelper's default queue_size (sizer: requests)
_DEFAULT_MIN_SIZE = 8192            # the batch processor's default send_batch_size


def base_type(name):
    return str(name).split("/", 1)[0]


def is_legacy_batch(name):
    return base_type(name) == LEGACY


def is_batch_processor(name):
    return base_type(name) in (LEGACY, SUCCESSOR)


def _get(block, path):
    cur = block
    for k in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(k)
    return cur


def _ensure(block, path):
    cur = block
    for k in path:
        if not isinstance(cur.get(k), dict):
            cur[k] = {}
        cur = cur[k]
    return cur


def capability(etype, defaults):
    """(queue_path, native) for an exporter TYPE, or None when it cannot batch itself.

    `defaults` = {exporter_type: createDefaultConfig()} (catalog/contrib-defaults.yaml or a version
    snapshot). `queue_path` is where its exporterhelper sending_queue lives; `native` is the batch block
    it ships with when that queue already batches by default, else None."""
    dft = (defaults or {}).get(etype)
    if not isinstance(dft, dict):
        return None
    paths = [("protocol", "otlp", "sending_queue"), ("sending_queue",)] if etype in _LB_TYPES \
        else [("sending_queue",)]
    for path in paths:
        sq = _get(dft, path)
        if isinstance(sq, dict) and "batch" in sq:
            return path, (sq["batch"] if isinstance(sq.get("batch"), dict) else None)
    return None


def capability_for(block, etype, defaults):
    """`capability`, for one exporter BLOCK: rule 6 moves a loadbalancing exporter's batching to its
    own queue when the per-backend queue is off and its own is on."""
    cap = capability(etype, defaults)
    if cap and etype in _LB_TYPES and cap[0] != ("sending_queue",) and _queue_disabled(block, cap[0]):
        top = block.get("sending_queue") if isinstance(block, dict) else None
        if isinstance(top, dict) and top.get("enabled") is not False:
            return ("sending_queue",), None
    return cap


def _native_block(etype, native):
    """Rule 2: what to write for an exporter that batches by default."""
    if etype in NATIVE_BATCHING:
        return {}
    out = {"sizer": "items"}
    for k in ("min_size", "max_size", "flush_timeout"):
        if native.get(k) not in (None, 0, ""):
            out[k] = native[k]
    return out


def _queue_disabled(block, path):
    sq = _get(block, path)
    return isinstance(sq, dict) and sq.get("enabled") is False


def batch_settings(proc_block):
    """The `sending_queue.batch` equivalent of a batch processor block."""
    p = proc_block if isinstance(proc_block, dict) else {}
    out = {"sizer": "items",
           "min_size": int(p.get("send_batch_size", _DEFAULT_MIN_SIZE)),
           "flush_timeout": str(p.get("timeout", "200ms"))}
    if p.get("send_batch_max_size"):
        out["max_size"] = int(p["send_batch_max_size"])
    if p.get("metadata_keys"):
        out["partition"] = {"metadata_keys": list(p["metadata_keys"])}
    return out


def _requeue_in_items(sq, min_size):
    """Rule 4: keep the queue's nominal capacity once its entries stop being full batches."""
    if "sizer" in sq:
        return
    try:
        requests = int(sq.get("queue_size", _DEFAULT_QUEUE_REQUESTS))
    except (TypeError, ValueError):
        return                                  # an env ref or similar: not ours to rescale
    sq["sizer"] = "items"
    sq["queue_size"] = requests * max(int(min_size or _DEFAULT_MIN_SIZE), 1)


def exporter_batches(block, path):
    """Does this exporter block batch at the exporter (for an exporter whose queue lives at `path`)?"""
    sq = _get(block, path)
    return isinstance(sq, dict) and isinstance(sq.get("batch"), dict) and sq.get("enabled") is not False


def enable(block, cap, settings, etype=""):
    """Turn exporter batching on in `block` (mutated). Returns True if anything changed."""
    path, native = cap
    sq = _ensure(block, path)
    if isinstance(sq.get("batch"), dict):
        return False                            # already explicit: the config's own choice wins
    if native is not None:
        sq["batch"] = _native_block(etype, native)   # rule 2: keep the exporter's own tuning
        return True
    sq["batch"] = copy.deepcopy(settings)
    _requeue_in_items(sq, settings.get("min_size"))
    return True


def migrate_config(cfg, defaults):
    """Move batching from `batch` processors to the exporters, in place. Returns human notes for every
    pipeline that had to keep its processor (rule 1). Idempotent."""
    notes = []
    svc = cfg.get("service") if isinstance(cfg, dict) else None
    pipes = (svc or {}).get("pipelines") or {}
    exps = cfg.get("exporters") if isinstance(cfg.get("exporters"), dict) else {}
    procs = cfg.get("processors") if isinstance(cfg.get("processors"), dict) else {}
    for pname, pipe in pipes.items():
        if not isinstance(pipe, dict):
            continue
        plist = list(pipe.get("processors") or [])
        legacy = [p for p in plist if is_legacy_batch(p)]
        if not legacy:
            continue
        real = [e for e in pipe.get("exporters") or [] if e in exps]
        caps = {e: capability_for(exps[e], base_type(e), defaults) for e in real}
        blocked = sorted(e for e, c in caps.items() if c is None or _queue_disabled(exps[e], c[0]))
        if blocked:
            notes.append(f"pipeline '{pname}' keeps its batch processor: "
                         f"{', '.join(blocked)} cannot batch at the exporter")
            continue
        settings = batch_settings(procs.get(legacy[0]))
        for e in real:
            if not isinstance(exps[e], dict):
                exps[e] = {}
            if not exporter_batches(exps[e], caps[e][0]):
                enable(exps[e], caps[e], settings, base_type(e))
        pipe["processors"] = [p for p in plist if not is_legacy_batch(p)]
    used = {p for pipe in pipes.values() if isinstance(pipe, dict) for p in pipe.get("processors") or []}
    for name in [n for n in procs if is_legacy_batch(n) and n not in used]:
        del procs[name]
    return notes


# --- the gate (pure-Python mirror of policy/collector.rego) ---------------------------------------
# The rego cannot read harvested defaults, so it judges on what the config SAYS: an exporter batches
# when it carries an explicit `sending_queue.batch` map (top-level, or protocol.otlp for loadbalancing),
# or is a NATIVE_BATCHING type that has not switched it off.

def _says_batches(name, block):
    if not isinstance(block, dict):
        return False
    for path in (("sending_queue",), ("protocol", "otlp", "sending_queue")):
        sq = _get(block, path)
        if isinstance(sq, dict) and isinstance(sq.get("batch"), dict) and sq.get("enabled") is not False:
            return True
    if base_type(name) in NATIVE_BATCHING:
        sq = block.get("sending_queue")
        if not isinstance(sq, dict):
            return True
        return sq.get("batch", "unset") is not None and sq.get("enabled") is not False
    return False


def policy_violations(cfg):
    """[(pipeline, message)] — exactly what collector.rego denies/warns about batching.

    deny: a non-empty pipeline with no batch processor sends to an exporter that does not batch.
    warn: a pipeline keeps a `batch` processor although every exporter it feeds batches itself."""
    out = []
    exps = cfg.get("exporters") if isinstance(cfg.get("exporters"), dict) else {}
    pipes = ((cfg.get("service") or {}).get("pipelines") or {})
    for pname, pipe in pipes.items():
        procs = pipe.get("processors") or []
        if not procs:
            continue
        real = [e for e in pipe.get("exporters") or [] if e in exps]
        if any(is_batch_processor(p) for p in procs):
            if real and any(is_legacy_batch(p) for p in procs) and all(_says_batches(e, exps[e]) for e in real):
                out.append((pname, "warn: redundant batch processor"))
            continue
        for e in real:
            if not _says_batches(e, exps[e]):
                out.append((pname, f"deny: exporter '{e}' sends unbatched data"))
    return out
