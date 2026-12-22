# Security policy

## Supported versions

Only the latest release gets security fixes.

## Reporting a vulnerability

Report it privately through [GitHub private vulnerability reporting](https://github.com/rWindz7/Serval/security/advisories/new). Do not open a public issue. Include the Serval version, your operating system, and the steps to reproduce.

You should get a first reply within 7 days.

## Security model

Serval controls DaVinci Resolve on your machine, so keep these points in mind:

- **`serval exec` runs any Python code inside Resolve**, with your user's permissions. Anything that can talk to the daemon can do the same. Do not let untrusted input or untrusted agents reach `serval exec` or `serval do`.
- **On macOS and Linux**, the daemon listens on a Unix socket created with mode `0600`, so only your user can connect. The CLI refuses a socket that belongs to another user.
- **On Windows**, the daemon listens on `127.0.0.1` only. Each connection must send a 256-bit random token, which is stored in `%LOCALAPPDATA%\serval\serval.endpoint`. Other processes running as your user can read that file.
- **Write operations change your project.** Preview them with `--dry-run`. Serval never saves the project for you.

Problems in DaVinci Resolve itself should go to Blackmagic Design.
