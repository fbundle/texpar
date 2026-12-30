# texpar

> [!CAUTION]
> PROJECT MADE ENTIRELY WITH AI - INCLUDING THIS README

Builds a LaTeX document in parallel: one `pdflatex` process per `\include`d file, merged into a single PDF. After an edit, only the files affected by it are compiled again.

Table of contents, cross-references, numbering, links, bookmarks and SyncTeX (jumping between source and PDF) work as in a normal build.

Works on macOS and Linux.

## Requirements

- `pdflatex` (TeX Live, MacTeX or MiKTeX)
- [uv](https://docs.astral.sh/uv/), which installs the Python dependency by itself on the first run (this needs internet once)

## Install

Put `texpar.py` in a folder that is on your `PATH`, for example `~/local_bin`, and make it executable:

```sh
mkdir -p ~/local_bin
cp texpar.py ~/local_bin/
chmod +x ~/local_bin/texpar.py
```

Check that it is found:

```sh
command -v texpar.py
```

If this prints nothing, add this line to `~/.zshrc` (macOS) or `~/.bashrc` (most Linux systems), then open a new terminal:

```sh
export PATH="$HOME/local_bin:$PATH"
```

## Use

```sh
texpar.py main.tex
```

This writes `main.pdf`, `main.synctex.gz` and `main.log` next to `main.tex`.

| Option | Effect |
|---|---|
| `-j 4` | use 4 processes (default: number of CPU cores) |
| `--clean` | forget earlier results and rebuild everything |
| `-shell-escape` | passed on to `pdflatex` |

## TeXstudio

1. In a terminal, print the command with your own paths, and copy the output:

   ```sh
   echo "$(command -v uv) run --script $(command -v texpar.py) ?ame > txs:///messages"
   ```

   It looks like this:

   ```
   /home/you/.local/bin/uv run --script /home/you/local_bin/texpar.py ?ame > txs:///messages
   ```

   The full paths matter: programs started from the Dock or a desktop menu often do not see the `PATH` of your terminal.

2. Open the settings:
   - macOS: **TeXstudio → Preferences**
   - Linux: **Options → Configure TeXstudio**

3. Tick **Show Advanced Options** at the bottom left.

4. Go to **Build → Default Compiler**, replace the content of the field with the command, and click **OK**.

5. Press **F5**. Progress appears in the Messages panel, then the PDF opens.

This applies to every project. To go back, put `txs:///pdflatex` in the same field.

## When it does a normal build

Some documents cannot be split safely. texpar then prints the reason and does a normal build, running `bibtex`, `biber` or `makeindex` when needed. This happens when the document:

- has no `\include` lines (`\input` does not count), or has an active `\includeonly`
- has a bibliography, an index or a glossary (run `makeglossaries` yourself)
- needs XeLaTeX or LuaLaTeX
- has an `\include` inside a group or a condition
- prints the total number of pages (`LastPage`)
- uses a macro that another chapter defines in a way texpar cannot follow
- reads a file outside its folder through a macro, such as `\newcommand{\styles}{../styles}`. Written directly, as in `\usepackage{../styles/foo}`, it works.

Some of these are only found by building. texpar remembers them; after fixing the cause, run it once with `--clean`.

## Speed

- The first build is the slowest, because LaTeX needs more than one pass. If the `.aux` files of a normal build are there, texpar starts from them.
- No build is faster than its slowest file, so splitting a long file, or one with many diagrams, helps.
- If an edit changes the number of pages of a chapter, the chapters after it are compiled again.
- If you see `the preamble could not be saved as a format`, the result is still correct, but every process loads the preamble again, which is slower.

## Cache

Work files are kept in a hidden folder, `.texpar`, next to `main.tex`. It contains its own `.gitignore`, so git does not see it.

You can delete it at any time; the next build starts from nothing. It survives moving or renaming the project.

## If something goes wrong

- **`env: uv: No such file or directory`**: the program that starts texpar does not find `uv`. Use the full path, as in the TeXstudio command above.
- **`permission denied`**: run `chmod +x` on `texpar.py`.
- **The result looks wrong**: run it with `--clean`. If it is still wrong, compare with plain `pdflatex main.tex`.
