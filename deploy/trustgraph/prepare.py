"""Turn a generated TrustGraph compose bundle into the slim, local-only setup.

Usage:
    python deploy/trustgraph/prepare.py GENERATED_DIR OUT_DIR

GENERATED_DIR is the unzipped output of
    tg-build-deployment --template 2.11 --latest-stable \
        --input deploy/trustgraph/config.json --platform docker-compose -o deploy.zip

What it changes, and why:
- Drops the Docling PDF decoder (1.35 GB) and the DuckDuckGo MCP server:
  Open Context sends TrustGraph plain text, and nothing should search the web.
- Publishes only the API gateway (8088) and the Workbench UI (8888), and only on
  127.0.0.1, so no other machine on the network can reach them.
- Removes the UI's proxies to trustgraph.ai demo services.
- Replaces the template's fixed Garage keys with random ones, and writes a random
  IAM bootstrap token to OUT_DIR/.env (gitignored). The OpenAI key is never
  written: run.ps1 passes it from OPENAI_API_KEY at start-up.
"""

from __future__ import annotations

import secrets
import shutil
import sys
from pathlib import Path

import yaml

DROP_SERVICES = ("document-decoder", "ddg-mcp-server")
PORTS = {
    "api-gateway": ["127.0.0.1:8088:8088"],
    "trustgraph-ui": ["127.0.0.1:8888:8888"],
}
GARAGE_KEYS = ("GARAGE_ACCESS_KEY", "GARAGE_SECRET_KEY", "GARAGE_RPC_SECRET", "GARAGE_ADMIN_TOKEN")


def new_garage_values() -> dict[str, str]:
    return {
        "GARAGE_ACCESS_KEY": "GK" + secrets.token_hex(12),
        "GARAGE_SECRET_KEY": secrets.token_hex(32),
        "GARAGE_RPC_SECRET": secrets.token_hex(32),
        "GARAGE_ADMIN_TOKEN": secrets.token_urlsafe(24),
    }


def prepare(src: Path, out: Path) -> list[str]:
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(src, out)
    compose_path = out / "docker-compose.yaml"
    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose["services"]

    for name in DROP_SERVICES:
        services.pop(name, None)

    for name, svc in services.items():
        svc.pop("ports", None)
        if name in PORTS:
            svc["ports"] = PORTS[name]

    ui = services["trustgraph-ui"]
    ui["command"] = ["service"]
    ui["volumes"] = [v for v in ui.get("volumes", []) if "/ui/bundle" not in v]

    # Swap every fixed Garage secret for a random one, in every file that holds it.
    old = {}
    for svc in services.values():
        env = svc.get("environment") or {}
        for key in GARAGE_KEYS:
            if key in env:
                old[key] = str(env[key])
    new = new_garage_values()
    compose_text = yaml.safe_dump(compose, sort_keys=False, width=1000)
    files = {compose_path: compose_text}
    for p in out.rglob("*"):
        if p.is_file() and p != compose_path and p.suffix in (".toml", ".yaml", ".json"):
            files[p] = p.read_text(encoding="utf-8")
    changed = []
    for p, text in files.items():
        before = text
        for key, value in old.items():
            text = text.replace(value, new[key])
        if text != before or p == compose_path:
            p.write_text(text, encoding="utf-8", newline="\n")
            changed.append(str(p.relative_to(out)))

    if len(old) != len(GARAGE_KEYS):
        missing = sorted(set(GARAGE_KEYS) - set(old))
        raise SystemExit(f"expected Garage settings not found: {missing}")
    for p in files:
        text = p.read_text(encoding="utf-8")
        leftover = [k for k, v in old.items() if v in text]
        if leftover:
            raise SystemExit(f"default Garage secrets still in {p.name}: {leftover}")

    (out / ".env").write_text(
        f"IAM_BOOTSTRAP_TOKEN=tg_{secrets.token_urlsafe(24)}\n"
        "OPENAI_BASE_URL=https://api.openai.com/v1\n",
        encoding="utf-8",
        newline="\n",
    )
    return changed


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    changed = prepare(Path(sys.argv[1]), Path(sys.argv[2]))
    print("prepared:", ", ".join(sorted(changed)))


if __name__ == "__main__":
    main()
