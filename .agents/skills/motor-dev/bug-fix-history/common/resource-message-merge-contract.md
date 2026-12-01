# [2026-11-24] Resource message test referenced a field removed on master

- **Symptom**: PR #1319 ARM UT failed with `AttributeError: 'RegisterMsg' object has no attribute 'ranktable'`.
- **Root cause**: The PR branch retained `RegisterMsg.ranktable`, but the CI pre-merge tree used the current model without that field. Pydantic ignored the obsolete input and the subsequent attribute assertion failed.
- **Why**: Only the source branch had been tested, rather than the source merged with the target branch.
- **Fix**: Test the supported `parallel_config` and `ft_capability` nested models instead of the removed ranktable payload.
- **Test interception**: Run `test_register_msg_round_trip_preserves_nested_models` on the pre-merge tree. It reproduced the original failure and passed after the change; the resources module also passed.
- **Scenario**: A test-only PR targets a branch whose model schema has changed since the PR base.
- **Keywords**: resources, RegisterMsg, ranktable, pre-merge, schema drift
