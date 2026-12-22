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
| `daemon/` | The resident ResolvePython daemon. It runs every Resolve API call, and the search behind `serval api`. Operations for `serval do` are listed in `OPS` in `daemon/ops.py`. |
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

1. If the op is a single call of a Resolve method, add it to `OPS` in `daemon/ops.py` with `_methods(...)`: the name of the method, then its parameters in order. They are passed by position, so only the last one may be optional without a default. Otherwise write a function in the matching daemon module (`item_ops.py` for clips, `timeline_ops.py` for timelines, tracks, bins, and the render queue) and add it with `_ours(...)`.
2. Declare the parameters in `OPS`: `name:kind` if required, `name?kind=default` if optional, then any `|alias`. `read_params` in `daemon/step.py` lists the kinds and checks the input before the op runs.
3. The function gets a `Step` (`daemon/step.py`): the parameters as a dict, and `s.timeline`, `s.targets`, `s.project`, `s.pool`, and `s.media_index`, which are looked up when first used. Get another timeline only through `get_timeline`, which lets a dry run follow timeline switches in a batch.
4. Choose the first argument of `_ours`. With `plain`, `clips`, or `graphs`, a dry run reports the preview without calling the function. With `own`, the function checks what it needs and returns `s.planned()` when `s.dry` is set.
5. Read values with `read` from `daemon/bridge.py`. It takes them as one tree and, where it can, gets them all with one script inside Resolve. Make a change with `call(obj, "Method", ...)`, which reports a method that this version of Resolve lacks.
6. If the op creates, moves, or renames something that a later op looks up, add it to `_NEEDS` in `daemon/batch_preview.py`. Dry runs use that table, and a batch uses it to drop what it remembers. If a lookup of your op could be satisfied by an earlier op, pass `need=` to its `ServalError`. If the op creates a timeline, add it to `_new_timeline` in `daemon/do_cmd.py`; if it makes another timeline current, add it to `_record`. In both cases also add it to `SWITCHES_TIMELINE` in `daemon/batch_preview.py`, after which a batch asks Resolve again for the current timeline.
7. Add the Resolve methods it calls to `tests/mock_resolve.py`, add a row to `_rows` in `tests/test_ops.py`, and add a test for its behavior.
8. Document it in `SKILL.md` and copy the file to `skills/serval/SKILL.md`.

## Changing what the daemon reads

`read` in `daemon/bridge.py` runs a Lua script inside Resolve where that was tested, and makes the same calls one by one elsewhere. The mock has no Lua. `test_the_lua_script_reads_what_single_calls_read` runs the script with the LuaJIT that comes with Resolve, and does nothing on a machine without one, such as the CI runners. After a change to the script, also run a few read-only commands against Resolve with `SERVAL_LUA=1` and `SERVAL_LUA=0` and compare the replies. If the script fails, the daemon log says so and the daemon makes single calls.

## Releases

Maintainers release by pushing a tag `vX.Y.Z` that matches the version in `Cargo.toml` and `.claude-plugin/plugin.json`. The release workflow builds the archives and attaches them to a GitHub release.
