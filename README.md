# csod-scraper

Pulls the text out of Cornerstone OnDemand (CSOD) training modules — both
click-through courses and videos — and writes Markdown you can hand to an LLM.

## How it's put together

Four commands that run in order. Each one writes a file the next one reads, so
you get to inspect the result before anything else happens.

| Command | What it does | Analogy |
| --- | --- | --- |
| `login` | Opens Chrome, you log in by hand, session persists on disk | one-time OAuth handshake; the profile dir is your token store |
| `discover` | Crawls listing pages into `targets.yaml` | component scan producing a list of beans |
| `probe` | Reports what each module actually contains | dry-run / `--debug` startup |
| `scrape` | Extracts text into `output/*.md` | the actual job run |

The scraper **never handles your password**. `login` just opens a browser and
waits; you type your credentials and MFA into the real SSO page, and the
session cookie lives in `browser-profile/` afterwards. Nothing in this repo
reads or stores what you typed.

## Setup

```bash
cd /Users/aaronkannonadmin/Documents/Projects/csod-scraper && python3 -m venv venv && ./venv/bin/pip install -e . && ./venv/bin/playwright install chromium
```

That puts a `csod-scrape` command in `./venv/bin/`, so you can run it from any
directory. `ffmpeg` is already on your machine.

`faster-whisper`, `pytesseract` and `Pillow` are already installed in the venv.
The one remaining piece is the tesseract binary for OCR — `brew install
tesseract` failed here because Homebrew doesn't have write access to
`/usr/local`, which needs your password:

```bash
sudo chown -R $(whoami) /usr/local/Cellar /usr/local/bin /usr/local/etc /usr/local/include /usr/local/lib /usr/local/opt /usr/local/sbin /usr/local/share /usr/local/var/homebrew && brew install tesseract
```

Skip that until `probe` says you have silent slide videos — OCR is the only
route that needs it.

## Using it

**1. Log in once.** Replace the URL with your tenant.

```bash
./venv/bin/csod-scrape --profile ./browser-profile login --url https://YOURTENANT.csod.com
```

**2. Find the modules.** Point it at your transcript and/or the catalog search
results for the electives you care about. Repeat `--listing` as needed.

```bash
./venv/bin/csod-scrape discover --listing "https://YOURTENANT.csod.com/ui/lms-learner-transcript/transcript"
```

This writes `targets.yaml` and scrapes nothing. Every entry starts at
`scrape: false`. Anything whose row mentioned *required / assigned / due /
compliance* is flagged `looks_mandatory: true` and sorted to the bottom — open
the file, read the list, and flip only the electives you want:

```yaml
targets:
  - title: "Intro to Kafka Streams"
    url: "https://yourtenant.csod.com/ui/lms-learning-details/app/course/abc-123"
    kind: course
    looks_mandatory: false
    scrape: true          # <- you flip this
```

**3. See what you're dealing with.** You said you weren't sure whether the
videos are narrated. This answers that without downloading anything big — it
grabs the first 60 seconds of each video and reports whether there's an audio
stream, then tells you which optional package to install.

```bash
./venv/bin/csod-scrape probe --limit 5
```

**4. Scrape.**

```bash
./venv/bin/csod-scrape scrape --out ./output
```

## How the text actually gets extracted

**Click-through modules.** It pages through with the Next button and collects
the text of each screen. Crucially, it finds that button through the DOM and
the accessibility tree — `[data-ref="next"]`, `aria-label="Next"`, "the button
whose accessible name is Continue" — and **never clicks screen coordinates**.
That's the direct fix for the inconsistent mouse placement you hit: SCORM
players (Storyline, Rise, Captivate) move their controls around depending on
slide layout and window size, so an (x, y) click drifts, but "the element named
Next" doesn't. It stops when there's no Next control, when the screen stops
changing, or at `--max-slides`.

There's a hardcoded blocklist it will never click: *submit, finish, mark
complete, exit, enroll, withdraw, purchase, rate*. It only moves forward.

Nav chrome and footers get stripped automatically — any line appearing on more
than 60% of screens is treated as boilerplate and dropped, which beats
maintaining selector blocklists per player.

**Videos.** A narrated deck carries *two different bodies of text*, so the
scraper captures both rather than taking whichever it finds first:

**What was said** — one of:

1. **Caption track** (`.vtt`/`.srt`) — perfect text, instant, no extra installs.
   Found by watching network traffic rather than parsing the player, so it works
   regardless of which player your tenant uses.
2. **Whisper** on the audio — good quality, slow. Used only when there's no
   caption track.

**What was printed on screen** — OCR of slide keyframes, captured *in addition*
to the narration. It samples at 1 fps and runs `mpdecimate` to drop
near-duplicate frames, so a 40-minute deck becomes ~one image per slide instead
of thousands. (ffmpeg's scene detection was tried first and rejected: on a
3-slide test deck it caught only one of two hard cuts at every threshold, and it
structurally cannot fire on frame 0, so the title slide was always lost.)

That split matters for your PowerPoints specifically. Presenters say "as you can
see here" while the slide holds the actual API names, config keys and numbers.
Transcribing only the audio silently drops exactly the material a wiki needs.
The two land in separate Markdown sections so you can always tell which is which.

Each file records its route in the front matter plus a `confidence` field. The
OCR section is always labelled separately and carries a warning, because OCR
reliably mangles acronyms, names and numbers. Check those against the source
before publishing.

### Whisper needs to download its model

The first transcription pulls model weights from `huggingface.co`. **That host
is unreachable from this machine** — I hit it during testing — so if your work
network blocks it too, transcription will fail. It fails *safely*: the run
records a warning, skips narration for the remaining modules rather than
retrying a 60-second timeout per video, and keeps going. If you need it, fetch
the model somewhere with access and point at the directory:

```bash
./venv/bin/csod-scrape scrape --whisper-model /path/to/faster-whisper-small
```

## Output

```markdown
---
title: "Intro to Kafka Streams"
source_url: "https://..."
text_source: captions
confidence: high
---

# Intro to Kafka Streams

## Narration (from the player's caption track — high fidelity)
...

## On-slide text (OCR — lower fidelity, verify names/numbers/acronyms)
...
```

Plus `output/manifest.json`, which lists what was scraped **and a `failures`
array** for modules that produced no text. Nothing is dropped silently — a
missing module you don't know about is the worst outcome when you're building
a wiki from this, so failures are printed at the end of the run and kept in the
manifest with their reason.

## Two things worth knowing before you run it

**It leaves footprints.** Launching a module is a real launch: CSOD records
launch events, and SCORM content commits progress/completion status back to the
LMS as you page through it. Your training transcript will show these modules as
opened, and possibly as in-progress or complete. For electives that's probably
what you want anyway, but it's not a read-only operation and there's no way to
make it one — the content only loads once the LMS has been told you started it.
This is also why the mandatory-training flagging exists: you don't want this
marking a compliance course complete on your behalf.

**Check your data-handling policy.** You're the one who raised compliance, so
just flagging the part that isn't about the trainings being elective: this
copies internal training content onto local disk, and the whole point is to
paste it into an LLM afterwards. If that LLM is a consumer service rather than
something your employer sanctions, the sensitivity of the *content* matters
independently of whether the *training* was optional. Worth a glance at the
acceptable-use policy before step 4, not step 1.

## Tuning

| Flag | Use when |
| --- | --- |
| `--settle 2000` | slides animate in slowly and you're capturing them half-rendered |
| `--max-slides 400` | a long module got truncated |
| `--video-text ocr` | force OCR even when Whisper would run |
| `--video-text none` | click-through text only, skip videos entirely |
| `--whisper-model medium` | narration is being transcribed sloppily |
| `--keep-video` | you want to eyeball the video the OCR came from |
| `--delay 5000` | be gentler on the work server |
| `--headless` | don't open a visible window (login always shows one) |

`--limit 2` on your first real run is a good idea.

## Tests

```bash
cd /Users/aaronkannonadmin/Documents/Projects/csod-scraper && ./venv/bin/python tests/run_tests.py
```

56 checks against a local fake SCORM module, a video page with a caption track,
a narrated slide deck, and a fake CSOD transcript listing — all served from
`tests/fixture/` on a random local port. It never touches your work server.
Fixtures are generated on first run with ffmpeg and macOS `say`.

Re-run it after you adjust `NEXT_SELECTORS` or `LO_PATTERNS`. It will catch a
tweak that stops the walker finding slides, and it asserts the walker never
clicks Submit, that a dead link can't poison the next module, and that failed
modules still get recorded.

## When it doesn't work

CSOD tenants differ a lot, so expect to adjust:

- **`discover` finds nothing** — your tenant uses URL patterns not in
  `LO_PATTERNS` in [discover.py](csod_scrape/discover.py). Open a module, copy
  the URL, add a regex. You can also skip discovery entirely and write
  `targets.yaml` by hand.
- **Only one screen captured** — the Next button isn't matching. Run without
  `--headless`, watch which control it should press, and add its selector to
  `NEXT_SELECTORS` in [extract.py](csod_scrape/extract.py).
- **No video detected** — the player may only request media after real
  interaction. Raise `--media-wait`, or run visibly and press play yourself
  while it's waiting.
- **Everything fails after a while** — your SSO session expired. Re-run `login`.
