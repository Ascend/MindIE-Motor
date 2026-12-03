# [2026-11-17] External copyright with a complete Mulan header was rejected

- **Symptom**: `check_header.py --check` reported a missing license for an external contributor's complete Mulan PSL v2 header.
- **Root cause**: `_has_license` recognized the Huawei copyright prefix rather than the complete license body.
- **Why**: Copyright ownership and the project's license declaration were treated as the same identifier.
- **Fix**: Preserve the existing Huawei recognition and accept a nonempty external copyright only when the entire remaining Mulan block matches.
- **Test interception**: `tests/pre_commit/test_check_header.py` checks LF/CRLF preservation, missing or altered bodies, empty authors, fixer idempotence and unchanged Huawei-header acceptance through `main` and `process_file`.
- **Scenario**: New contributors retain their copyright while contributing under the project's existing license.
- **Keywords**: check-header, copyright, Mulan, external contributor.
