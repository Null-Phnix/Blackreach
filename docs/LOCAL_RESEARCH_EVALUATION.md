# Evaluate a local model on a private report site

The [local research evaluation](../examples/local_research_eval.py) uses real
Chromium and a model already installed in Ollama. The model chooses every
action. The test checks the answer against fixture data generated separately
from the agent.

Choose a local completion model by its exact tag. The example below uses
`qwen3-vl:4b-instruct`. The evaluation checks the local Ollama catalog first.
It refuses missing models, known cloud tags, remote aliases and embedding-only
models. It never requests a model download.

```sh
uv sync --locked --extra dev --extra server
uv run python -m playwright install chromium
uv run python examples/local_research_eval.py --model qwen3-vl:4b-instruct --seed 13
```

For a single exercise, add `--case read`, `--case follow`, `--case compare` or
`--case insufficient`. The JSON report goes to stdout and short progress
messages go to stderr. Exit 0 means every selected exercise passed. Timing
includes browser startup and model loading. A cold start can be much slower
than a subsequent decision.

| Exercise | Independent check |
| --- | --- |
| Read | The answer gives the active record code and cites its page. |
| Follow | The browser reaches the current report from the catalog and cites the report itself. The archive has a different code. |
| Compare | The answer gives April and May totals in order and cites both documents. Extra numbers can fail this strict format check. |
| Insufficient | The only available document cannot satisfy a request for two distinct sources. The expected outcome is a budget stop with no success or citations. |

The browser restricts navigation to the temporary loopback site. It allows
read-only navigation actions on synthetic pages. Each exercise has a fresh
browser and temporary database. The report records which documents actually
loaded, which paths were cited, and whether a success claim passed the
independent check. No model notes or page excerpts appear in the result.

A seed changes the report codes, counts and catalog order. It does not make
a model deterministic. Different seeds are variations of four exercises.
Passing them does not establish open-web reliability, factual accuracy on
arbitrary questions, or performance with a signed-in browser.
