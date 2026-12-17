# Save a cited brief

`blackreach brief` researches one question and saves a short brief with
numbered citations. Huginn finds and reads the pages. Your configured model
drafts claims. Code then checks every quote before anything is written.

```sh
blackreach brief "What is the half-life of carbon-14?"
```

This writes `brief-<date>-what-is-the-half-life-of-carbon-14.md` in the
current folder and prints how many claims were kept and dropped.

## What you need

- A running Huginn that has the `POST /v1/evidence` endpoint. Set
  `HUGINN_URL` (default `http://127.0.0.1:7432`) and the key in
  `HUGINN_API_KEY` or `HUGINN_API_KEY_FILE`, the same settings Blackreach
  search uses.
- A model provider with a key, set up with `blackreach config`. Pick one for
  a single run with `--provider` and `--model`.

## Options

| Option | Effect |
| --- | --- |
| `-o, --output FILE` | Write to this file. The folder must exist. |
| `--pdf` | Save a PDF in place of Markdown. Uses the Playwright Chromium already installed for Blackreach. |
| `--force` | Replace the output file if it exists. Without it an existing file is never touched. |
| `--sources N` | How many readable pages Huginn should find, 1 to 10. Default 5. |
| `--url URL` | Read only this page and do not search. Repeat for up to 20 pages. |
| `-p, --provider`, `-m, --model` | Model for this run. Default: the configured provider and its model. |

## What the check does

The model gets the question and the numbered page text. The prompt tells it
that page text is untrusted data. Each source sits between markers that carry
a random token, so a page cannot end its own block and pose as a new source.
The model must answer in JSON: each claim names one source number and copies
one exact quote.

Code keeps a claim only when all of these hold:

- its id appears once in the reply. Two claims with the same id are both
  dropped, since a reference to that id could mean either;
- the source number is one Huginn returned;
- the quote has at least four words and does not contain `[...]`, the mark
  Huginn puts between separate passages;
- the quote is in the text of that source, with whitespace collapsed and
  nothing else changed. A quote that is real but sits in another source is
  dropped.

The short answer is shown only when every claim it rests on survived and
each reference is a whole number. A disagreement is shown only when its
references are all whole numbers and kept claims from two or more sources
remain on it. The brief's "Checks" section counts what was dropped and why.

The output path, the question and the source list come from your command and
from Huginn, never from the model. In the Markdown, every piece of page and
model text sits in a code span, so it shows exactly as written: no link,
entity, HTML, emphasis or heading can come from a page. The PDF escapes the
same text as HTML.

## The file

1. The question, the time and the model.
2. A short answer with the claims it rests on.
3. Each claim with its source number and the checked quote.
4. Where the sources disagree, both sides.
5. The checks: claims proposed, kept and dropped, with reasons.
6. The sources with their addresses and the read date. A page served from
   Huginn's cache says so, since it was read earlier.
7. The pages that could not be read, with Huginn's reason.

The file is written to a temporary name and then moved into place, so a
failed run never leaves half a brief.

## When it fails

The command exits 1 and writes nothing when:

- Huginn finds no usable evidence. The message lists each page it skipped and why.
- No claim survives the check, or the model finds nothing to claim.
- The model's reply is not the agreed JSON.
- Huginn answers 404 for `/v1/evidence`. That Huginn is older than the
  endpoint: update it.
- Huginn refuses the key, cannot be reached, cuts its answer short, or
  answers with a redirect. A redirect is never followed, so the key is not
  sent anywhere else.
- Huginn's answer does not have the expected shape, or a source has no
  `http` or `https` address with a host. A citation the reader cannot open
  is refused.
- The file cannot be written, for example a full disk. The message names the
  path, and no partial file is left.
- The output file exists and `--force` was not given. A symlink at that
  name counts, even one that points nowhere. So does a name that cannot be
  looked up, for example in a folder without search permission. This is
  checked before Huginn or the model is asked, so nothing is spent.
- More than 20 `--url` pages are given. This exits 2, as a usage error.

## What it does not prove

The check proves that each quote is on the page as Huginn read it. It does
not prove that the claim written above the quote says the same thing, or that
the page is right. Read the quotes, not only the claims.

## Choosing a model

The command was tested on 2026-12-16 with local Ollama `qwen2.5:7b` only, not
with a hosted model such as xAI. That model's default context is 4096 tokens,
so use `--sources 3` with it: three pages of 2,500 characters came to about
2,200 to 2,800 prompt tokens. A model this small often misquotes, breaks the
JSON, or makes no claim. Each of those runs exits 1 with no file. Retry, or use
a stronger model. Do not loosen the check.
