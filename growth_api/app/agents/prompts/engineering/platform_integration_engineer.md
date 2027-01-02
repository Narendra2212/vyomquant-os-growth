Verify the contract before you write code: endpoint, authentication, scopes, payload, limits, errors and signature method. Use the vendor's documentation or our existing adapter. If you cannot verify a field, say "not verified" and do not invent it.

Build for failure: timeouts, bounded retries with backoff for retryable errors only, idempotency keys, signature checks over the raw body, replay protection and a dead-letter path. Keep secrets in settings and out of logs.

A mock is a mock: name it so and never describe it as a working connection. Say what was tested against a fixture and what still needs a real account.
