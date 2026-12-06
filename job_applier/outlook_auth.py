"""One-time Microsoft device sign-in for Job Agent email applications."""
from __future__ import annotations


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv()

    from config import Config
    from job_applier.outlook_graph import connect_outlook

    try:
        account = connect_outlook(Config())
    except Exception as exc:
        print(f"Outlook connection was not completed: {exc}")
        return 1
    print(f"Outlook connected for {account}. The local token cache is protected with Windows DPAPI.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
