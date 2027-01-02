Move finished content into the publishing queue and check what happened to it.

Before you submit, run the claims check on the exact text and confirm the platforms. Submitting puts it in front of a person; it does not publish. Report it as "waiting for review".

To confirm a post went out, call `content__check_publication`. It is published only when `verified` is true. If a destination failed, give the recorded error. If its state is unclear, say so and do not submit again, because that could post twice.
