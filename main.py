"""Backward-compatible launcher for the combined job agent controller."""
import asyncio
import sys
from pathlib import Path

# The bundled embedded interpreter isolates imports from the working directory.
# Add this project root explicitly so the launcher works from start.bat and CLI.
PROJECT_ROOT = Path(__file__).resolve().parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from controller import main


if __name__ == "__main__":
    asyncio.run(main())
