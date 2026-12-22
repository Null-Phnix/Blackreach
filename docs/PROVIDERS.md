# Provider requests and troubleshooting

Existing saved provider/model choices are preserved. `blackreach models` lists
known model IDs, not the models your account has permission to call. For a custom
ID, choose the provider first and use `/model <id>` or `run --provider ... --model ...`.

OpenAI GPT-5/6 and o-series reasoning models use Responses in auto mode. Legacy
OpenAI models and compatible providers keep Chat Completions. `api_mode: chat`
or `api_mode: responses` can explicitly select an OpenAI endpoint; a compatible
endpoint may not support Responses. The adapter never substitutes another model.
Responses requests set `store: false`; reasoning models do not receive temperature.

Provider entries under `providers` in the existing config accept these settings:

```yaml
providers:
  openai:
    default_model: gpt-6-luna
    max_tokens: 4096
    timeout_seconds: 60
    max_retries: 3
    retry_delay: 1
    reasoning_effort: low
    api_mode: auto
```

For Ollama, `num_gpu_layers` sets how many model layers go on the GPU. Leave it
out to let Ollama fit as many as the free GPU memory holds. A number forces that
many, and `0` runs on the CPU only. Forcing all layers fails with out of memory
when other programs hold part of the GPU.

For xAI, `reasoning_effort` is sent to `grok-4.3`, `grok-4.5`, `grok-4.6` and
`grok-4.7`, and to no other Grok model, because xAI refuses it elsewhere. The
default is `grok-4.7` at `high`. `service_tier: priority` asks xAI to serve the
request ahead of standard traffic, at twice the token price. It is off by
default. xAI's own "Grok 4.7 Fast" is not on its API.

```yaml
providers:
  xai:
    default_model: grok-4.7
    reasoning_effort: high
    service_tier: priority
```

Blackreach takes a provider's key from the first of these that has one: the
environment (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GOOGLE_API_KEY`,
`XAI_API_KEY`), the system keyring, then `~/.blackreach/config.yaml`. A key in
the environment is never written to the file. If the file or keyring holds
another key, unset the variable to use the saved one.

If `config.yaml` has a YAML error, Blackreach runs on default settings and
names the file and line. It refuses to save a setting until the file is fixed,
so the keys in it are kept.

This excerpt is not a replacement for your configuration. Keep credentials in
an environment variable or the supported keyring workflow; do not paste them
into diagnostics or public reports. Model choices shown here require account access.

`max_retries` retains its historical name but means total attempts, including
the first. Only transient connection, timeout, rate-limit, and service failures
are retried. SDK retries are disabled where available so loops do not multiply.
Authentication, permissions, missing models, billing quota and invalid settings
stop immediately. After retries are exhausted, the agent receives a terminal
provider error rather than calling the same failing provider every step.

Responses reasoning and visible output share `max_tokens`. If that budget is
exhausted, no partial JSON action is accepted. Increase the configured budget or
reduce reasoning effort deliberately; the agent does not raise spend itself.
Timeouts bound transport operations, not a strict whole-run wall-clock deadline.
A cancelled or retried request may still have incurred provider usage.

`blackreach doctor --offline --json` checks local prerequisites without model
requests. It confirms the browser executable exists, not that Chromium launched.
The controlled recovery example tests browser launch and state recovery locally.

Provider adapters are covered with mocked SDK responses. Successful tests do not
prove that an account can access every listed model or that a live model can
complete arbitrary tasks. Current API guidance: https://developers.openai.com/api/docs/guides/reasoning
