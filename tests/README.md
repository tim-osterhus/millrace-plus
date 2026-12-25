# Millrace Plus tests

Default pytest collection includes all current router tests and four public package boundary modules.
Public standalone CI runs metadata, assets, package boundaries, test support boundaries and catalog tests without Core.
The full suite uses the matched Core 0.23.3 and OS 0.23.2 distributions.
See [public validation](../docs/public-validation.md) for pytest collection, CI shards, and optional proofs.
The historical manifest/resource/domain-engine contracts and their tests are retired.
No retired test is counted as passing or hidden behind a skip.
