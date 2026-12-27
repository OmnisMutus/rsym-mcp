# Roadmap

What is likely to come next. The order can change, and there are no dates. Ideas and reports are welcome as [issues](https://github.com/OmnisMutus/rsym-mcp/issues).

## 0.6.0: smaller, more useful answers

- **Less overhead per search.** Nearly half of a default answer is metadata that isn't counted in the token budget.
- **Quiet cancellations.** The server answers a cancelled request with an error, but MCP expects no reply.

## Later

- **Getting agents to use it.** Agents often forget to check memory. This matters more than further search tuning.
- **Optional embeddings.** Search matches words, not meaning. `also` helps, but about half of the reworded questions in our tests still miss.

## Not planned

- New features for the TypeScript server in [`legacy/`](./legacy/).
- A hosted service. Memory stays on your machine.
