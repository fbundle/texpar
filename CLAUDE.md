# texpar

Builds a LaTeX document in parallel: one `pdflatex` per `\include`d file, merged into one PDF, with only changed files recompiled.

- `texpar.py`: the whole program, a uv script (Python >= 3.10, only dependency `pikepdf`)
- `README.md`: for users. Update it whenever behaviour, options or setup change.

Target: macOS and Linux. Ignore Windows. Main user setup: macOS, MiKTeX, TeXstudio.

```sh
texpar.py main.tex            # build
texpar.py main.tex --clean    # forget the cache first
```

## The one rule

The PDF must be the same as from a normal build. Never produce a wrong PDF silently.

When a document might not split safely, raise `NotParallel(reason)`: `main()` prints the reason and calls `normal_build()`. A slow correct build is fine, a fast wrong one is not. The reason should name the command and the file.

## How it works

A chapter is a map S -> S x Pages, where S is the state of TeX. texpar guesses S for every part, runs all parts at once, and repeats until nothing changes (a fixed point). `None` is the front matter (everything before the first `\include`), and the other parts are the `\include`d files. Text between two `\include` lines belongs to the part after it, text after the last one to the last part.

What is carried from part to part:

| State | How |
|---|---|
| Counters, page number | read from `\@setckpt` in the `.aux`, predicted by `chain()`, set by `setup()` |
| Macros, settings, page styles | found by `declarations()`, replayed at the start of later parts |
| Running heads | `MARKS`: a page with the right marks is typeset and discarded |
| Labels | `\newlabel` lines of other parts are put in the part's `main.aux` |
| Table of contents, lists | `lists()`, written before the run of any part that prints them |

Each part has a key (a hash of everything it depends on). It is compiled only when the key changes.

## Map of the code

- **Tables at the top**: `DECL` (declarations to replay, with number of arguments), `REFUSE` and `GLOBAL` (cannot be replayed), `WHOLE` (features that need one run), `HIDDEN` (counters that never print). Most new cases only need an entry here.
- **`DUMP`, `MARKS`, `ANCHORS`**: TeX code put in `texpar-state.tex`. Parts report back with `\@gobble{TEXPAR ...}` lines in the `.aux`, read by `said()`.
- **`mask()`**: blanks comments and verbatim but keeps every position. Search in masked text, cut from the original.
- **`Doc.__init__`**: splits the document and does all checks that need no TeX run.
- **`source()`**: rewrites `../file` to `texpar-upN/file`, because parts run in another folder. `UP` undoes this in logs and SyncTeX.
- **`make_format()`**: saves the preamble as a TeX format (`main.fmt`).
- **`job()`, `chain()`, `record()`, `build()`**: dependencies and the fixed-point loop.
- **`seed()`**: first build only, starts from the `.aux` files of a normal build.
- **`check_macros()`**: catches macros that `declarations()` could not see.
- **`merge_pdf()`, `merge_synctex()`**: merging.
- **`normal_build()`**: the fallback, also runs `bibtex`, `biber`, `makeindex`.

Cache, in the project: `.texpar/<main>/` with `front/`, `u-<file>/`, `fmt/` and `state.json`.

## Things that are easy to break

- **Line numbers.** The generated `main.tex` keeps each `\include` on its original line, otherwise SyncTeX jumps to the wrong place.
- **The format may silently not load.** TeX Live and MiKTeX want different options, so `make_format()` probes them, and each run checks `\texparfmt`. If a run fails with the format, it is tried again without it.
- **Log lines wrap** at 79 characters in MiKTeX. Remove newlines before matching long messages.
- **Link targets.** hyperref numbers some anchors with running counters. `ANCHORS` starts them far apart in each part, so names do not clash.
- **Page labels.** hyperref counts the discarded page of `MARKS`, so its counter is reset there.
- **Page numbers in labels** only matter if something prints them (`\pageref` and similar). `shown()` drops them otherwise, which saves many runs.
- **Labels can have other shapes**, for example `\newlabel{tocindent-1}{0pt}` in amsart.
- **Parts without pages**: with hyperref, a broken PDF is left behind. Delete it.
- **Dates.** Parts that print `\today` depend on the day (`DATED`). The front matter always does.
- **Moving the project** must keep the cache valid: no absolute paths in keys, and SyncTeX is merged again.
- **SyncTeX tag 1** (`main.tex`) is shared by all parts. All other tags are made unique.

## Testing

There is no test suite in this folder yet. To check a change, build a copy of a project with texpar, build another copy with plain `pdflatex` until it settles, and compare:

- words and their positions on every page (`pdftotext -bbox`, tolerance about 1 pt)
- link targets, bookmarks and page labels (`pikepdf`)
- `synctex view` and `synctex edit` at random points

Projects worth covering:

- classes: `book` with `\frontmatter`, `\part` and `\appendix`, `amsart` with counters running through all files, `memoir`, KOMA-Script
- macros and settings defined inside chapters, `\tableofcontents` inside a chapter, `\input` inside a chapter, `../` paths
- microtype, babel, hyperref, cleveref
- every reason for a normal build

Then make random edits, rebuild without `--clean`, and compare again. Caching bugs only show up this way. Also test a build that starts from old `.aux` files, a TeX error, a missing file, and a moved project.

Differences that are not bugs:

- Shifts under 1 pt near the first footnote of a part. LaTeX's own `\includeonly` does the same.
- A label defined twice: a normal build uses the last definition everywhere, texpar prefers the one in the same file.

In Claude's cloud sandbox, TeX cannot read files in hidden folders. Test there with a copy where `CACHE = 'texpar-cache'`.

## Known limits

- Options starting with `-h` or `-j` do not reach `pdflatex`: `-halt-on-error` prints the help, `-jobname=x` is an error.
- Bibliographies always mean a normal build. Plain BibTeX could run in parallel: collect the `\citation` lines of all parts, run `bibtex`, and share the `\bibcite` lines like labels. biblatex would be much harder.
- Saving the preamble as a format is untested with MiKTeX.
- When a chapter changes its number of pages, all later chapters are recompiled.
- No build is faster than its slowest file.
