"""`python -m shotloom` starts the service."""
import os

import uvicorn

# Bound to this machine only: the service has no login, and its callers run beside it.
HOST = "127.0.0.1"

if __name__ == "__main__":
    uvicorn.run("shotloom.api:app", host=HOST, port=int(os.environ.get("SHOTLOOM_PORT", "8300")))
