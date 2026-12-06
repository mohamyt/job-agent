# Upstream attribution

The ATS form discovery and application flow is adapted from [Yaima/agent-apply](https://github.com/Yaima/agent-apply), commit `e5061bc`, under the MIT license. The original license is preserved beside this file.

Job Agent modifications include the DeepSeek answer adapter, unattended submission after the existing sheet eligibility gate, confirmation-only success reporting, pending-action handling, local credential filling, the project cursor marker, and candidate-specific document mapping. The upstream tracker, discovery pipeline, candidate profile, and CLI are not used. Job Agent owns the surrounding application policy and all Google Sheets updates.
