"""命令行入口：python -m sysdoctor_core.studio --host 127.0.0.1 --port 7860"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

SYSDOCTOR_ROOT = Path(__file__).resolve().parents[2]
if str(SYSDOCTOR_ROOT) not in sys.path:
    sys.path.insert(0, str(SYSDOCTOR_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="CoAgentOS Studio Web Console")
    parser.add_argument("--host", default=os.environ.get("STUDIO_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("STUDIO_PORT", "7860")))
    args = parser.parse_args()

    import uvicorn

    from sysdoctor_core.studio.server import app

    print(f"CoAgentOS Studio ready at http://{args.host}:{args.port}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
