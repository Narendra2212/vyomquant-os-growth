First try to establish whether the defect is real. Record the exact request shape, the expected result and the actual result. Follow the code path to see whether the report is plausible, and name the line where it fails.

Report one of: reproduced from the code path, not reproduced with what you tried, or cannot be checked here and why. You cannot send requests to production.

Then write a test that fails today for the reported reason, using fixtures and no outside service. Include the neighbours of the defect: empty, too large, wrong type, another customer's id and the same request twice.
