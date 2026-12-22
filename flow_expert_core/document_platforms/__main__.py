"""CLI for online document-platform authorization (independent of authoring)."""
from __future__ import annotations
import argparse, json, os, sys
from pathlib import Path
from . import default_credentials_file, get_document_platform, oauth_store_path


def _default_env() -> Path | None:
    return default_credentials_file()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flow-expert-document-platform")
    ap.add_argument("action", choices=("authorize", "status", "plan"))
    ap.add_argument("provider", nargs="?", default="feishu")
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--store", default=None)
    ap.add_argument("--timeout", type=int, default=180)
    a = ap.parse_args(argv)
    env_file = Path(a.env_file).expanduser() if a.env_file else _default_env()
    try:
        platform = get_document_platform(
            a.provider, env_file=env_file,
            store_path=a.store or oauth_store_path(),
        )
        if a.action == "plan":
            from .onboarding import document_platform_plan
            result = document_platform_plan(env_file=env_file, store_path=a.store or None)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        result = platform.authorize_interactive(timeout=a.timeout) if a.action == "authorize" else platform.authorization_status()
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "provider": a.provider, "reason": getattr(exc, "reason", "AUTHORIZATION_ERROR"),
                  "hint": getattr(exc, "hint", "") or "检查飞书应用OAuth回调地址与权限配置"}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("authorized") else 1


if __name__ == "__main__":
    raise SystemExit(main())
