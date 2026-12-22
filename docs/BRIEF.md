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

- A running [Huginn](https://github.com/Null-Phnix/Huginn) that has the
  `POST /v1/evidence` endpoint. Set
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

The model sees the page text exactly as Huginn sent it, Markdown included.
It is told to copy a quote exactly, keeping every bracket, link address and
mark, and to choose a sentence with no link in it when it can. A quote that
leaves out link syntax is not on the page, so it is dropped. Code once
reduced links to their words, but each version of that rule changed some
other Markdown text it should have kept, so it was removed.

A table row can be a quote: `| Date | 9 November 1989 |` in the info table of
a page about the fall of the Berlin Wall. The row does not say what happened
on that date, so the page title or the heading must. When neither does, the
model is told to start the quote at the row above that does, such as
`| Event | Sinking of the Titanic |`. It is also told to state the fact and
not to write "Wikipedia says", since the quote does not name the site.

The model must answer in JSON: each claim names one source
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
- before matching, whitespace is collapsed on both sides. Only whitespace
  is ignored. Every word, digit, capital and punctuation
  mark must match exactly. The brief prints the quote as matched.

Two more checks follow for a claim whose quote holds:

- Every number and month in the claim must be in its quote or its heading.
  `1,000` and `1000` count as the same number, `.5` as `0.5`, and
  `1989-11-09` names November. Every digit belongs to a number, so none is
  passed over: `09.11.1990` and `1.2.3`, with two dots in one number, hold
  their whole numbers 9, 11, 1990 and 1, 2, 3. A comma that is not a
  thousands comma parts two numbers, so `(1.2,3.4)` holds 1.2 and 3.4, as
  `(1.2, 3.4)` does. A hyphen, dash or minus sign before a
  digit is a sign where it follows no letter or digit, so `-5` is not `5`
  and `(4,-5)` holds -5, but "carbon-14" holds 14 and a date holds no
  negative. A month word with a capital first letter is a month ("May",
  "MAY", "Nov"), and so is a full name in any case ("june"). An
  all-lower-case "may", "march" or short form such as "sep" counts only
  beside a number, joined by a space, dot, comma, hyphen or slash, or by
  "of": "1 may 1931", "09-nov-1989", "5th of may". So "it may open" names
  no month. Only English month words and plain ASCII letters are read.
  Nothing else is read as the same: `5,730` is not in `5700±30`, and the
  word "four" is not the digit 4. A number or month that
  the question itself names is allowed, since it names the subject:
  "carbon-14" needs no 14 in the quote. This costs no model time.
- The model is asked once more for each remaining claim, alone. It sees only
  the question, the claim, the quote, its heading and the page title, never
  the rest of the page or the other claims. When the quote comes from a table
  whose first row Huginn sent, it sees that row too, so it knows which column
  a number is in. It answers `supports` yes or no with a short reason. The
  title may say what the quote is about and nothing more: a number or date
  that is only in the title does not pass the check above. A no drops the claim. A reply that is not the agreed JSON counts
  as no. A provider error stops the brief, as it does for the draft.

A claim dropped by these two checks is listed under "Checks" with its
reason, since its quote is real page text. A claim whose quote is not on
the page is only counted there. The command prints one line on stderr for
every dropped claim, with its source, reason, claim and quote, one line for
a dropped short answer, and one line for each support check with its time.
Model and page text in the log is one JSON string, cut to 600 characters
before it is quoted, so it stays whole JSON on one line. Every character
that does not print is written as a `\u` escape, so the log cannot send
terminal control codes or turn the text direction. A dropped item that is
not a claim is logged as the JSON text of it. That is the run's log.

A kept claim names the heading of the passage its quote came from, so a date
or a name that sits in a heading reaches the reader. When the same quote sits
under two different headings, no heading is named. Huginn's passage places
must be in page order, without overlap, or the source has no headings. A passage that was left
out to fit the model's context (see below) is not checked against, since the
model never saw it.

The short answer is shown only when every claim it rests on survived,
each reference is a whole number, and every number and month in it is in
those claims. The question's own numbers give the short answer no
allowance. A short answer that rounds `5700±30` to `5,730` is not shown. A disagreement is shown only when its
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
- No claim survives the checks, or the model finds nothing to claim.
- The model's reply is not the agreed JSON.
- The sources do not fit in the model's context even with one passage each.
  Use fewer `--sources`.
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

When the reply is not the agreed JSON, is cut off at the output limit, or no
claim survives the checks, the model gets one second try. The second prompt
adds what went wrong, with the quotes that failed, and says that a quote
must be a whole sentence, a whole table row or a whole heading. When a claim failed the number
or support check, it also says the quote must state the claim with every
number and date. Those quotes came from
pages, so they sit between fresh random markers, marked as untrusted data,
and the note is held to the 256 tokens kept for it. There is never more than one second try, and a reply
with no claims at all gets none. If the second try fails too, the message
says so and gives the first failure.

## What it does not prove

The check proves that each quote is on the page as Huginn read it, and that
each number and month in a claim is in its quote. It does not know which
number goes with which word: "5 m and 10 ft" holds the same numbers as
"10 m and 5 ft". Whether the quote supports the claim is the model's own
judgment, made on the quote, its heading and the page title, and a small
model can get it wrong. Nothing proves the page is right. Read the quotes,
not only the claims.

## How much of each page is read

Huginn sends the passages whose words fit the question best, up to a number
of characters for each page. It compares words, not meaning, so on a long
Wikipedia page the reference list can fit better than the sentence that
answers. A hosted model gets up to 8,000 characters of each page. Ollama gets
2,500, since its context has no room for more.

Measured on 2026-12-22 with `grok-4.7` at low effort, five questions, each on
the same pages at both sizes: at 2,500 characters four were answered, at 8,000
all five. A brief took about 16,700 prompt tokens in place of 10,100, over all
its model calls. More room does not always bring the answer: Wikipedia's Mount
Everest page gave no height at 2,500, 8,000 or 20,000 characters, since lists
of references and links took the room.

To change the sizes, edit `HOSTED_CHARS_PER_SOURCE` and
`OLLAMA_CHARS_PER_SOURCE` in `blackreach/brief.py`. Huginn takes 500 to
20,000.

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

The command was tested with xAI `grok-4.7` at low effort and with local Ollama
`qwen2.5:7b`. Use `--sources 3` with the local model. A model this small still
misquotes at times, or makes no claim. Such a run exits 1 with no file after
its one second try. Retry, or use a stronger model. Do not loosen the check.
