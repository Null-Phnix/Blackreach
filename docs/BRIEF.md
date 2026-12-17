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
Each source is cut into the passages Huginn chose, and each passage starts
with a `Section:` line that gives the heading it sits under on the page. A
heading is shown only when Huginn's passage places add up exactly to the text
it sent. Otherwise the source is one passage with no heading.

One Markdown form is shown to the model as its visible words: a plain link,
`[half-life](https://example.org/x)`, which becomes `half-life`. Its words hold
no bracket or backslash. Its address starts with `http://`, `https://`,
`mailto:`, `/`, `#`, `./` or `../` and holds no space, quote, bracket,
backslash or angle bracket, so a reduction only ever removes an address.
Everything else stays exactly as the page wrote it: images, links with a
title, links over two lines, the outer link of a nested pair, links with
marks in their words, and links to anything that is not an address. Text
that holds a backtick, a `~~~` fence or a `<` is not reduced at all, since
a link there may be code or part of an HTML tag or autolink. Neither is a
line indented as code. A quote that leaves out such link syntax does not
match and is dropped, which is the safe side. A quote is first matched as
written, so a copy of the text the model was shown holds. Only then is a
link in the quote reduced. The text is cut at each `[...]` gap mark before
any reduction, so no reduction can join text that was apart on the page.
One regular expression does the reduction, and no part of it reads past the
next bracket, so a page full of brackets cannot slow it down. The model must answer in JSON: each claim names one source
number and copies one exact quote. With Ollama the reply is held to a JSON
schema, so the model cannot send broken JSON.

Code keeps a claim only when all of these hold:

- its id appears once in the reply. Two claims with the same id are both
  dropped, since a reference to that id could mean either;
- the source number is one Huginn returned;
- the quote does not contain `[...]`, the mark Huginn puts between
  separate passages;
- the quote is either at least four words inside one passage of that
  source, or one whole section heading of that source, of any length. A
  quote that is real but sits in another source is dropped;
- before matching, both the quote and the page text have plain links
  reduced to their visible words and whitespace collapsed. Only plain link
  syntax and whitespace are ignored. Every word, digit, capital and punctuation
  mark must match exactly. The brief prints the visible words.

A kept claim names the heading of the passage its quote came from, so a date
or a name that sits in a heading reaches the reader. When the same quote sits
under two different headings, no heading is named. Huginn's passage places
must be in page order, without overlap, or the source has no headings. A passage that was left
out to fit the model's context (see below) is not checked against, since the
model never saw it.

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
2. Whether the kept claims answer the question. After the check, the model
   is asked one more time for a yes or no on the kept claims. This line is
   the model's own judgment and says so: code does not check it. When the
   model gives no usable yes or no, the line says "Not known".
3. A short answer with the claims it rests on.
4. Each claim with its source number, its section heading and the checked quote.
5. Where the sources disagree, both sides.
6. The checks: claims proposed, kept and dropped, with reasons. It also says
   when a second try made the brief, and how many passages were left out to
   fit the model's context.
7. The sources with their addresses and the read date. A page served from
   Huginn's cache says so, since it was read earlier.
8. The pages that could not be read, with Huginn's reason.

The file is written to a temporary name and then moved into place, so a
failed run never leaves half a brief.

## When it fails

The command exits 1 and writes nothing when:

- Huginn finds no usable evidence. The message lists each page it skipped and why.
- No claim survives the check, or the model finds nothing to claim.
- The model's reply is not the agreed JSON.
- The sources do not fit in the model's context even with one passage each.
  Use fewer `--sources`.

When the reply is not the agreed JSON, is cut off at the output limit, or no
quote survives the check, the model gets one second try. The second prompt
adds what went wrong, with the quotes that failed. Those quotes came from
pages, so they sit between fresh random markers, marked as untrusted data,
and the note is held to the 256 tokens kept for it. There is never more than one second try, and a reply
with no claims at all gets none. If the second try fails too, the message
says so and gives the first failure.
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

## Context size with Ollama

Ollama cuts a prompt that does not fit its context and says nothing, so the
brief sets the context for each run. It counts one token for every three
characters of the prompt, which over-counts web text. It adds 256 tokens for
a second-try note and 1024 for the reply, then rounds up to a power of two,
at least 4096, so that runs share one loaded model: a new size makes Ollama
load the model again. With Ollama the reply is capped at 1024 tokens. A
hosted provider keeps its own configured output budget.

The context never goes above 4096 tokens. That is the only size proven to
load on the machine this was built on, an 8 GB GPU shared with other
programs. On 2026-12-17 a load at 8192 timed out, and on 2026-12-16 runs
after a load at 32768 crashed the Ollama runner. To raise the limit on a
larger GPU, change `OLLAMA_CONTEXT_LIMIT` in `blackreach/brief.py`.

When the sources do not fit, passages are left out one at a time until they
fit. Each time, the last passage goes from the source with the most text
among those that still have two or more. The model never sees a
left-out passage, and no quote is checked against one. The brief's "Checks"
section says how many passages were left out. If one passage of each source
still does not fit, the run fails and asks for fewer `--sources`.

If Ollama still reports that the prompt filled the context, the run fails
with a message, so no answer to a cut prompt is used. Hosted providers get no
context size: their context holds every source.

## Choosing a model

The command was tested with local Ollama `qwen2.5:7b` only, not with a hosted
model such as xAI. Use `--sources 3` with it. A model this small still
misquotes at times, or makes no claim. Such a run exits 1 with no file after
its one second try. Retry, or use a stronger model. Do not loosen the check.
