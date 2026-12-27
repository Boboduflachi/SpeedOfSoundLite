"""SpeedOfSound entry point: `python run.py` (or `uvicorn app.main:app`)."""
import os

import uvicorn

if __name__ == "__main__":
    port = int(os.environ.get("SOUNDTST_PORT", "8000"))
    print(f"SpeedOfSound starting on http://0.0.0.0:{port}")
    uvicorn.run("app.main:app", host="0.0.0.0", port=port, log_level="info")
