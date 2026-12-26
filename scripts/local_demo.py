"""Start one isolated offline process with disposable individual access codes."""
import os
import tempfile
from pathlib import Path

import uvicorn

from scripts.create_accounts import main as create_accounts


def main():
    with tempfile.TemporaryDirectory(prefix="creditlife-") as directory:
        os.environ["CREDITLIFE_IDENTITIES_FILE"] = str(Path(directory) / "identities.json")
        os.environ["CREDITLIFE_OFFLINE"] = "1"
        os.environ["CREDITLIFE_CORS_ORIGINS"] = ""
        os.environ.pop("CREDITLIFE_API_KEY", None)
        for setting in ("CREDITLIFE_POSTGRES_DSN", "CREDITLIFE_SENTINELS", "CREDITLIFE_STATE_DIR", "CREDITLIFE_SESSION_REDIS_URL", "CREDITLIFE_SESSION_TTL"):
            os.environ.pop(setting, None)
        create_accounts(("north", "south"))
        uvicorn.run("api.main:app", host="127.0.0.1", port=18761, access_log=False)


if __name__ == "__main__":
    main()
