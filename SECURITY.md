# Security policy

## Report a vulnerability

Use [GitHub private vulnerability reporting](https://github.com/optimizationcontextprotocol/conformance/security/advisories/new).
Include the runner's version, Python version, binding and a minimal example using synthetic data. Omit credentials,
customer data and private infrastructure details. Keep sensitive reports out of public issues.

## Run the runner safely

- A definition package's reference evaluator is executable code, and the runner runs it. Review the source of a
  package before you give it to the runner. A digest identifies content and says nothing about its safety.
- The runner sends many requests, some of them malformed on purpose, and starts solves. Run it against a server you
  operate or have permission to test.
- The servers in `examples/servers` are for tests on loopback. Do not expose them to a network.
