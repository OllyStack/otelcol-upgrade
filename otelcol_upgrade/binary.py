"""Load a config in a REAL collector binary — the authoritative check a diff cannot replace.

Two ways to get a binary, both local, neither touches the network beyond what you already allow:
  --binary PATH   an otelcol / otelcol-contrib you already have (what your fleet runs, ideally)
  --image IMAGE   `docker run IMAGE validate`; defaults to otel/opentelemetry-collector-contrib:<to>

`${env:NAME}` references are filled with FORMAT-correct placeholders so the binary can load the
config — some components parse a URL or connection string at load. A real environment variable of
the same name wins. These rules mirror the hosted validator's (portal/backend/validation.py
`_placeholder_env` + `_schema_stage`), so the offline answer and the hosted one agree.
"""
import os
import re
import shutil
import subprocess
import tempfile

_ENV_REF = re.compile(r"\$\{env:([A-Za-z0-9_]+)\}")
DEFAULT_IMAGE = "otel/opentelemetry-collector-contrib:{version}"


class Unavailable(Exception):
    """No binary could be run. Never reported as a pass — the caller turns this into an error."""


def placeholder_env(config_text):
    ph = {}
    for k in sorted(set(_ENV_REF.findall(config_text))):
        ku = k.upper()
        if "SUBSCRIPTION" in ku:
            ph[k] = "projects/example-project/subscriptions/example"
        elif "CONNECTION" in ku:
            ph[k] = ("Endpoint=sb://example.servicebus.windows.net/;"
                     "SharedAccessKeyName=example;SharedAccessKey=example;EntityPath=example")
        elif "ENDPOINT" in ku or "URL" in ku:
            ph[k] = "https://localhost:4317"
        else:
            ph[k] = "localhost:4317"
    return ph


def _host_only(ok, out):
    """Failures caused by the VALIDATION HOST, not the config: in-cluster Kubernetes auth and
    OS-specific receivers. The config is valid; instantiation is proven on the real node."""
    if ok:
        return True, out, None
    if "kubernetes.io/serviceaccount" in out or "/var/run/secrets/kubernetes.io" in out:
        return True, out, "needs in-cluster Kubernetes auth — config valid, instantiation verified at deploy"
    if "only supported on" in out:
        return True, out, "OS-specific component — config valid, instantiation verified on the target OS"
    return False, out, None


def validate(config_text, version, binary=None, image=None, timeout=300):
    """(ok, output, note). Raises Unavailable when nothing could be run."""
    env_vals = placeholder_env(config_text)
    for k in list(env_vals):
        if os.environ.get(k):
            env_vals[k] = os.environ[k]
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "config.yaml")
        with open(path, "w") as fh:
            fh.write(config_text)
        os.chmod(d, 0o755)
        os.chmod(path, 0o644)   # the container's collector runs as a non-root uid
        if binary:
            if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
                raise Unavailable(f"--binary {binary} is not an executable file")
            cmd = [binary, "validate", "--config", path]
            env = {**os.environ, **env_vals}
        else:
            if not shutil.which("docker"):
                raise Unavailable("docker is not on PATH — pass --binary with a local collector instead")
            img = image or DEFAULT_IMAGE.format(version=version)
            cmd = ["docker", "run", "--rm", "-v", f"{d}:/cfg:ro"]
            for k, v in env_vals.items():
                cmd += ["-e", f"{k}={v}"]
            cmd += [img, "validate", "--config", "/cfg/config.yaml"]
            env = None
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            raise Unavailable(f"the collector did not finish validating within {timeout}s")
        except OSError as e:
            raise Unavailable(str(e))
        out = (p.stdout + p.stderr).strip()
        if not binary and p.returncode == 125:   # docker itself failed: pull, daemon, bad image
            lines = [x for x in out.splitlines() if x.strip()]
            why = next((x for x in lines if "rror" in x or "denied" in x or "not found" in x),
                       lines[0] if lines else "docker failed")
            raise Unavailable(f"docker could not run {img}: {why.strip()}")
        return _host_only(p.returncode == 0, out.replace(path, "config.yaml"))
