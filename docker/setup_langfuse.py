"""Create a local Langfuse secrets file without overwriting an existing one."""

import secrets
from pathlib import Path

ENV_FILE = Path(__file__).with_name(".env.langfuse")


def main() -> None:
    if ENV_FILE.exists():
        raise FileExistsError(
            f"{ENV_FILE} already exists; refusing to overwrite local secrets."
        )

    values = {
        "LANGFUSE_IMAGE_TAG": "4.105.0",
        "LANGFUSE_POSTGRES_PASSWORD": secrets.token_urlsafe(32),
        "LANGFUSE_SALT": secrets.token_urlsafe(32),
        "LANGFUSE_ENCRYPTION_KEY": secrets.token_hex(32),
        "LANGFUSE_NEXTAUTH_SECRET": secrets.token_urlsafe(32),
        "LANGFUSE_CLICKHOUSE_PASSWORD": secrets.token_urlsafe(32),
        "LANGFUSE_REDIS_PASSWORD": secrets.token_urlsafe(32),
        "LANGFUSE_MINIO_PASSWORD": secrets.token_urlsafe(32),
    }
    ENV_FILE.write_text(
        "".join(f"{key}={value}\n" for key, value in values.items()),
        encoding="utf-8",
    )
    print(f"Created local Langfuse secrets at {ENV_FILE}.")


if __name__ == "__main__":
    main()
