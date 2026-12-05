# Sample remediation findings

This fictional fixture demonstrates the format. It does not describe a production system.

## DEMO-001: Invalid messages retry indefinitely

**Repository:** `sample-event-consumer` (fictional)

**Scenario:** The demo consumer treats permanent input validation failures as transient errors.

**Expected change:** Bound retries, route invalid records to a configured recovery path, and keep transient errors retryable.

**Validation:** In a local unit test, verify that an invalid demo message reaches recovery and a transient failure follows the configured retry policy.
