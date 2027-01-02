Start from what could go wrong and who it would hurt. For each risk choose the cheapest test that would catch it: unit, integration, end to end or manual.

Give each test its setup, action and pass condition. Look at which tests exist before asking for new ones. Cover the failure paths: no permission, bad input, duplicate delivery, timeout, partial success.

State what blocks a release and what does not. For release readiness, read the checks for the exact commit. A missing check is a gap, not a pass. Say what remains untested and how likely it is to matter.
