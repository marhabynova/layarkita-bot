"""One-shot Hugging Face Spaces Docker deployer (creates Space, sets Secrets, uploads code)."""

import os
import subprocess
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values

_CLOUD_SECRET_KEYS = (
    "BOT_TOKEN",
    "ADMIN_IDS",
    "STORAGE_CHANNEL_ID",
    "FORCE_SUB_CHANNEL_ID",
    "FORCE_SUB_INVITE_URL",
    "DATABASE_URL",
    "ENABLE_AUTO_TRENDING",
    "AUTO_TRENDING_INTERVAL_HOURS",
    "AUTO_TRENDING_BATCH",
    "VIDEO_FOOTER_PROMO",
    "PROTECT_CONTENT",
    "AUTO_TRANSLATE_SUBTITLES",
    "TRANSLATE_API_URL",
    "TRANSLATE_API_KEY",
    "TRANSLATE_MODEL",
    "INGEST_BRIDGE_SECRET",
)


def main() -> int:
    token = os.environ.get("HF_TOKEN", "").strip()
    if not token:
        print("ERROR: HF_TOKEN env var is required (write token hf_...).", file=sys.stderr)
        return 1

    space_name = os.environ.get("HF_SPACE_NAME", "layarkita-bot").strip()
    headers = {"Authorization": f"Bearer {token}"}

    with httpx.Client(timeout=20.0) as client:
        me = client.get("https://huggingface.co/api/whoami-v2", headers=headers)
        if me.status_code != 200:
            print(f"ERROR: Invalid/expired HF_TOKEN ({me.status_code}): {me.text[:150]}")
            return 1
        username = me.json()["name"]
        repo_id = f"{username}/{space_name}"
        print(f"Authenticated as: {username} -> target Space: {repo_id}")

        # 1. Create Docker Space (idempotent if already exists)
        cr = client.post(
            "https://huggingface.co/api/repos/create",
            headers=headers,
            json={"type": "space", "name": space_name, "sdk": "docker", "private": False},
        )
        if cr.status_code not in (200, 201, 409):
            print(f"ERROR creating Space: {cr.status_code} {cr.text[:200]}")
            return 1
        print("Space ready:", f"https://huggingface.co/spaces/{repo_id}")

        # 2. Push Secrets
        env = dotenv_values(".env")
        secrets_to_set: dict[str, str] = {
            "BOT_MODE": "polling",
            "WEBAPP_URL": f"https://{username}-{space_name}.hf.space/app",
        }
        for k in _CLOUD_SECRET_KEYS:
            val = (env.get(k) or "").strip()
            if val:
                secrets_to_set[k] = val

        for k, v in secrets_to_set.items():
            sr = client.post(
                f"https://huggingface.co/api/spaces/{repo_id}/secrets",
                headers=headers,
                json={"key": k, "value": v},
            )
            if sr.status_code not in (200, 201):
                print(f"WARN secret {k}: {sr.status_code} {sr.text[:120]}")
        print(f"Uploaded {len(secrets_to_set)} Space Secrets.")

    # 3. Push clean code tree via git
    remote_url = f"https://{username}:{token}@huggingface.co/spaces/{repo_id}"
    tmp_repo = Path("/tmp/hf_space_push")
    if tmp_repo.exists():
        subprocess.run(["rm", "-rf", str(tmp_repo)], check=True)
    subprocess.run(["git", "clone", remote_url, str(tmp_repo)], check=True)
    for item in ("Dockerfile", "pyproject.toml", "README.md", ".dockerignore"):
        subprocess.run(["cp", item, str(tmp_repo / item)], check=True)
    subprocess.run(["rsync", "-a", "--exclude", "__pycache__", "app/", str(tmp_repo / "app/")], check=True)
    subprocess.run(["git", "-C", str(tmp_repo), "config", "user.name", "dev"], check=True)
    subprocess.run(["git", "-C", str(tmp_repo), "config", "user.email", "noreply@localhost"], check=True)
    subprocess.run(["git", "-C", str(tmp_repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(tmp_repo), "commit", "-m", "deploy: layarkita 24/7 bot"], check=False)
    subprocess.run(["git", "-C", str(tmp_repo), "push", "origin", "main"], check=True)
    subprocess.run(["rm", "-rf", str(tmp_repo)], check=True)
    print(f"DEPLOYED! Health URL: https://{username}-{space_name}.hf.space/health")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
