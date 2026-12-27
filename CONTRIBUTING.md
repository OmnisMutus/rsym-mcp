# Contributing

Bug reports, questions and pull requests are welcome. For anything larger than a small fix, please open an issue first so we can agree on the approach.

## Set up

```bash
git clone https://github.com/OmnisMutus/rsym-mcp.git
cd rsym-mcp/rsym-mcp
pip install -e .
python -m unittest discover -s tests
```

The package lives in [`rsym-mcp/`](./rsym-mcp/). [`rsym-mcp/SPEC.md`](./rsym-mcp/SPEC.md) describes how it is meant to behave.

## Pull requests

- **Add a test** that fails without your change.
- **Keep it standard library only.** Optional extras are fine; required dependencies are not.
- **Changing search?** Run `python benchmarks/search_eval.py --suite repo` before and after, and put both results in the pull request, including anything that got worse.
- **Changing behaviour?** Update `SPEC.md` and the README too.
- **Never commit real data.** No memory databases, private questions or real secrets, including in tests.

CI runs the tests on Python 3.10 to 3.13. The TypeScript server in [`legacy/`](./legacy/) only gets fixes that keep it safe to run.

Contributions are licensed under the [MIT License](./LICENSE).
