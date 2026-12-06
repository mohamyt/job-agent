# Job Seeker

This folder contains job discovery and match scoring:

- `searcher.py` searches supported job boards and writes relevant matches to the shared Google Sheet.
- `job_matcher.py` scores listings against the shared CV profile using DeepSeek.

Run this folder's `start.bat` for a search-only CLI session; it does not connect to Discord. To use the seeker with Discord commands and notifications as well as the CLI, run the parent project's `main.py` or `start.bat`. Keep that controller running, and do not run another bot-enabled launcher at the same time.

The terminal accepts the same `!` commands as Discord, including `!start`, `!status`, `!target`, and `!help`.

Configuration, dependencies, Discord/DeepSeek integrations, scraper adapters, CV files, Google Sheets credentials, and runtime data live in the parent project folder. See `..\README.md` for setup.
