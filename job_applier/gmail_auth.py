"""One-time local OAuth setup for Gmail reading and sending."""
from pathlib import Path
import sys

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv()

    from config import Config
    from integrations.gmail_api import connect_gmail
    try:
        account = connect_gmail(Config())
    except Exception as exc:
        print(f"Gmail connection was not completed: {exc}")
        return 1
    print(f"Gmail connected for {account}. The local token cache is protected with Windows DPAPI.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
