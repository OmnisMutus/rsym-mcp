# Security

## Reporting a problem

Please don't put details of a vulnerability in a public issue.

Use **Report a vulnerability** on the repository's [Security tab](https://github.com/OmnisMutus/rsym-mcp/security) if it is shown. If it isn't, open an issue that says only that you have found a security problem, and a maintainer will arrange a private way to share it.

Include the version, what an attacker could do, and the steps to reproduce it. Use made-up secrets in examples.

## Supported versions

Fixes go into the latest release on PyPI. Please check that the problem is still there before you report it.

## What to expect from it

- Memory is an **unencrypted** SQLite file. Anyone who can read the file can read what it holds.
- Secrets are removed by pattern matching before storage. That catches common formats, not everything, so a missed secret is a bug worth reporting but not a broken guarantee.
- The optional HTTP server binds to `127.0.0.1`. Set `RSYM_HTTP_TOKEN` before exposing it beyond your machine.
