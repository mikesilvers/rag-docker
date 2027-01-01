"""The hosted answer model's overlay, resolved without starting it (#1105). Host-side, standard library, Python 3.9+.

    python3 anthropic_config.py CHECKOUT

Resolves CHECKOUT's docker-compose.yml, alone and with each other mode file, with
and without docker-compose.anthropic.yml through `docker compose config` (which
creates no container, volume or network), under a project name that is neither
rag-docker nor rag-verify, with no .env file and none of the caller's COMPOSE_*,
RAG_* or ANTHROPIC_* variables. Checks that the overlay adds only the api's three
settings and the key file's secret, and that Compose refuses it without
ANTHROPIC_API_KEY_FILE. The key file is a made-up path that is never read.
Prints each problem; exits 0 or 1.
"""
import json
import os
import subprocess
import sys

PROJECT = "rag-anthropic-config"
KEY_FILE = "/nonexistent/anthropic_api_key"
OVERLAY = "docker-compose.anthropic.yml"
MODES = (None, "docker-compose.lan.yml", "docker-compose.query-only.yml", "docker-compose.external-ollama.yml",
         "docker-compose.references.yml", "docker-compose.anonymous-qa.yml", "docker-compose.telemetry.yml")
SETTINGS = {"ANSWER_LLM_PROVIDER": "anthropic", "ANTHROPIC_MODEL": "",
            "ANTHROPIC_API_KEY_FILE": "/run/secrets/anthropic_api_key",
            # The daily spending cap and its prices (#1110), off by default.
            "DAILY_SPEND_CAP_USD": "0", "ANTHROPIC_INPUT_USD_PER_MTOK": "0",
            "ANTHROPIC_OUTPUT_USD_PER_MTOK": "0"}


def compose(checkout, files, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "RAG_", "ANTHROPIC_", "DAILY_SPEND_CAP_USD"))}
    args = [arg for name in files if name for arg in ("-f", os.path.join(checkout, name))]
    return subprocess.run(
        ["docker", "compose", "--env-file", os.devnull, "-p", PROJECT, *args, "config", "--format", "json"],
        cwd=checkout, env={**env, **extra}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, universal_newlines=True, timeout=120)


def resolve(checkout, files, **extra):
    result = compose(checkout, files, **extra)
    if result.returncode != 0:
        raise RuntimeError("docker compose config failed: " + result.stderr.strip())
    return json.loads(result.stdout)


def problems(base, hosted):
    """What the overlay changes other than its own settings and secret."""
    found = []
    changed = json.loads(json.dumps(hosted))
    api = changed["services"]["api"]
    added = {name: api["environment"].pop(name, None) for name in SETTINGS}
    if added != SETTINGS:
        found.append("the api's settings must be {}, not {}".format(SETTINGS, added))
    mounts = [(m.get("source"), m.get("target")) for m in api.pop("secrets", [])]
    if mounts not in ([("anthropic_api_key", SETTINGS["ANTHROPIC_API_KEY_FILE"])], [("anthropic_api_key", None)]):
        found.append("the api must mount only the key's secret, not {}".format(mounts))
    files = {name: secret.get("file") for name, secret in changed.pop("secrets", {}).items()}
    if files != {"anthropic_api_key": KEY_FILE}:
        found.append("the only secret must be the host's key file, not {}".format(files))
    if changed != base:
        found.append("the overlay changes more than the api's three settings and its secret")
    return found


def main(argv):
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    checkout = os.path.realpath(argv[1])
    found = []
    try:
        for mode in MODES:
            files = ["docker-compose.yml", mode]
            pair = resolve(checkout, files), resolve(checkout, files + [OVERLAY], ANTHROPIC_API_KEY_FILE=KEY_FILE)
            found += ["{}: {}".format(mode or "docker-compose.yml alone", p) for p in problems(*pair)]
        refused = compose(checkout, ["docker-compose.yml", OVERLAY])
        if refused.returncode == 0 or "ANTHROPIC_API_KEY_FILE" not in refused.stderr:
            found.append("without ANTHROPIC_API_KEY_FILE, Compose must refuse the overlay and name it")
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        found.append(str(exc))
    for problem in found:
        print("    " + problem, file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
