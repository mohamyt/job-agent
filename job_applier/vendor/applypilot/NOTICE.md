# ApplyPilot engine notice

The form automation engine in `tools/` is adapted from [ApplyPilot](https://github.com/madnessbrainsbl/applypilot), licensed under the MIT License in `LICENSE`.

The Job Agent keeps its own seeker, eligibility rules, Google Sheets status and checkbox updates, schedule, Discord/CLI commands, and application goal tracking. The vendored engine handles non-Greenhouse/Lever application forms and fills/submits only a selected application. Its AI provider list is restricted to the already-authorized DeepSeek endpoint. Passwords and one-time codes are handled locally and are excluded from form-answer prompts. Browser stealth, anti-detection, and automated CAPTCHA-solving behavior are disabled.
