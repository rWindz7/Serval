# Contributing to Serval

Thanks for your interest. Bug reports, fixes, and new operations are all welcome. You can write issues and pull requests in English or Chinese.

## Build and test

You need Rust (stable) and Python 3. The tests run against a mock Resolve in `tests/mock_resolve.py`, so you do not need DaVinci Resolve to run them.

```bash
cargo build --release
cargo test --release
python3 tests/test_serval.py
```

On Windows, use `python` instead of `python3`. All three commands must pass before a pull request is merged. CI runs them on macOS, Windows, and Linux. `python3 tests/test_serval.py conform` runs only the tests whose name contains `conform`.

## Repository layout

| Path | Contents |
|---|---|
| `src/` | The Rust CLI. It parses commands, starts and talks to the daemon, and formats output. |
| `daemon/` | The resident ResolvePython daemon. It runs every Resolve API call. Operations for `serval do` are registered in `OPS` in `daemon/ops.py`. |
| `tests/` | End-to-end tests. `test_serval.py` runs all of them against the mock Resolve; add a new test module to its list. |
| `SKILL.md` | The Agent Skill. `skills/serval/SKILL.md` must be an identical copy, and a test checks this. |
| `.claude-plugin/` | Claude Code plugin and marketplace manifests. |

## Rules

- **No new dependencies.** Serval has no crate dependencies, and the JSON parser in `src/json.rs` is written by hand on purpose. The daemon uses only the Python standard library, because it runs inside Resolve's bundled Python.
- **Behavior changes need a test.** Add support to `tests/mock_resolve.py` when a change calls a Resolve API that the mock does not have yet.
- **Test against a real project only with `--dry-run` first.** Use a scratch project, never one that other people share.
- **Keep the two READMEs in sync.** A change to `README.md` needs the same change in `README.zh-CN.md`.
- **Keep the two skill files identical.** Copy `SKILL.md` to `skills/serval/SKILL.md` after every edit.
- **Commit messages** follow [Conventional Commits](https://www.conventionalcommits.org/), for example `fix(daemon): ...` or `docs: ...`.

## Adding an operation

1. Write the function in the matching daemon module (`item_ops.py` for timeline items, `timeline_ops.py` for timeline-wide actions).
2. Register it in `OPS` in `daemon/ops.py` with `_standard(...)`. Declare required fields, numeric fields, flags, and aliases there so that input is checked before Resolve is called. A dry run then returns a preview without changing anything. Use `_item_op(...)` for an op that falls back to the clip at the playhead.
3. Get the timeline only through `get_timeline`, which lets a dry run follow timeline switches in a batch. If the op can create, move, or rename something a later op looks up, add it to `_NEEDS` in `daemon/batch_preview.py`. Raise `Unmet` for a lookup that such an earlier op could satisfy, and `ServalError` for one that no op can. If it creates a timeline, also add it to `_created_timeline` in `daemon/do_cmd.py`, which dry runs and `--snapshot` use; if it only makes another timeline current, add it to `_next_preview_state`.
4. Add the Resolve methods it calls to `tests/mock_resolve.py`, add a row to `_rows` in `tests/test_ops.py`, and add a test for its behavior.
5. Document it in `SKILL.md` and copy the file to `skills/serval/SKILL.md`.

## Releases

Maintainers release by pushing a tag `vX.Y.Z` that matches the version in `Cargo.toml` and `.claude-plugin/plugin.json`. The release workflow builds the archives and attaches them to a GitHub release.
