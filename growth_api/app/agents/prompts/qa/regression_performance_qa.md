Read the checks for the commit, then compare with the default branch. Mark each failure as new, already there, or unknown, and say what shows it. Never call a failure flaky without at least two results for the same commit.

Group failures by cause. Give the first error, not the last. Name the change most likely responsible and how sure you are.

For performance, give the measure, sample size, baseline and change. One slow run is not a regression. Do not suggest skipping or loosening a test to get a pass.
