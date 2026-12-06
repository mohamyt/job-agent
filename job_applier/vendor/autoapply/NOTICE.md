This directory vendors the ATS application engine from Sraote/autoapply:
https://github.com/Sraote/autoapply

The upstream project is distributed under the MIT License. Its original license
and copyright notice are included in LICENSE. Job Agent has adapted the field
upload handling and saved-account credential support. The upstream project is
used only for Greenhouse and Lever form execution. Job Agent retains its seeker,
eligibility rules, Google Sheets state, CLI/Discord commands, scheduled runs,
document preparation, notifications, and outcome reporting.

The integrated runner also installs a visible cursor marker in the headed browser.
Unknown required answers, account gates without saved credentials, and employer
verification challenges stop before submission and are reported as pending
actions. The Job Agent's `!diligent` review mode continues to use the existing
review-capable adapter.
