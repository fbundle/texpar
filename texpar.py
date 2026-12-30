#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pikepdf>=9",
# ]
# ///
r"""texpar: build a LaTeX document with one pdflatex per \include'd file.

usage: texpar.py main.tex [-j N] [--clean] [extra pdflatex options]

Each \include'd file is compiled in its own process. It is given what a normal
run would carry over from the files before it: counters, page number, macros and
settings, running heads, labels. This is repeated until nothing changes, and only
files whose input changed are recompiled. The parts are then merged into
main.pdf, main.synctex.gz and main.log. The preamble is loaded once and saved as a
TeX format, so that the processes do not each load it again.

If a document cannot be split safely (no \include, bibliography, index, another
engine, ...) texpar prints the reason and does a normal build instead.
Work files live in the hidden folder .texpar next to main.tex. It can be deleted at any time.
"""
import argparse, gzip, hashlib, json, os, re, shutil, subprocess, sys, time, warnings
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from pathlib import Path

import pikepdf
from pikepdf import Array, Dictionary, Name, OutlineItem

# page copying drops named destinations; merge_pdf resolves the links itself
warnings.filterwarnings('ignore', message='.*named destinations.*')

PLACES = ['~/bin', '/usr/local/bin', '/Library/TeX/texbin', '/opt/homebrew/bin',
          '/Applications/MiKTeX Console.app/Contents/bin']
CACHE = '.texpar'
PATH = os.pathsep.join([os.environ.get('PATH', '')] + [os.path.expanduser(p) for p in PLACES])
ENV = dict(os.environ, PATH=PATH, max_print_line='1000')

BUILD = {'.aux', '.log', '.toc', '.out', '.lof', '.lot', '.loe', '.gz', '.fls', '.fdb_latexmk',
         '.synctex', '.bbl', '.blg', '.bcf', '.bak', '.sav', '.swp', '.txss', '.txss2'}
TEXLIKE = {'.tex', '.sty', '.cls', '.cfg', '.def', '.clo', '.fd', '.ltx', '.tikz'}

# Commands whose effect outlives the file they are in -> number of {arguments}.
DECL = {c: n for n, cs in {
    0: '''appendix frontmatter mainmatter backmatter onehalfspacing doublespacing singlespacing raggedbottom
          flushbottom sloppy fussy twocolumn onecolumn restoregeometry makeatletter makeatother allowdisplaybreaks
          normalsize small footnotesize scriptsize large Large bfseries mdseries itshape upshape rmfamily sffamily
          ttfamily normalfont centering raggedright''',
    1: '''pagestyle pagenumbering graphicspath tikzset usetikzlibrary pgfplotsset lstset hypersetup setlist geometry
          newgeometry theoremstyle selectlanguage color fancyhead fancyfoot fancyhf lhead chead rhead lfoot cfoot rfoot
          linespread setstretch captionsetup tcbset mdfsetup declaretheorem urlstyle newcounter newlength newsavebox
          title author date numberwithin* undef''',
    2: '''newcommand renewcommand providecommand DeclareRobustCommand setlength addtolength newtheorem newtheorem*
          counterwithin counterwithout numberwithin definecolor newcommandx renewcommandx''',
    3: '''NewDocumentCommand RenewDocumentCommand ProvideDocumentCommand DeclareDocumentCommand newenvironment
          renewenvironment DeclarePairedDelimiter crefname Crefname colorlet definecolor''',
}.items() for c in cs.split()}
GLOBAL = {'gdef', 'xdef', 'global', 'newcounter', 'newtheorem', 'newlength', 'newsavebox', 'declaretheorem'}
REFUSE = {'titleformat', 'titlespacing', 'declaretheoremstyle', 'newtheoremstyle', 'AddToHook', 'AtBeginEnvironment',
          'AtEndEnvironment', 'BeforeBeginEnvironment', 'AfterEndEnvironment', 'AtEndDocument', 'AtBeginShipout',
          'patchcmd', 'apptocmd', 'pretocmd', 'newif', 'sbox', 'savebox', 'newwrite'}
REGISTER = re.compile(r'\\(parindent|parskip|baselineskip|tolerance|pretolerance|hbadness|vbadness|emergencystretch|hfuzz|'
                      r'vfuzz|arraycolsep|tabcolsep|abovedisplayskip|belowdisplayskip)\s*=?\s*-?[\d.]*\s*(\\\w+|[a-z]{2})?'
                      r'(\s*plus\s*[\d.]+\s*\w+)?(\s*minus\s*[\d.]+\s*\w+)?')
WHOLE = [   # features that need the whole document in one run
    (r'\\(no)?bibliography\b|\\printbibliography|\\addbibresource|\\begin\{thebibliography\}', 'it has a bibliography'),
    (r'\\(printindex|makeindex|index)\b', 'it has an index'),
    (r'\\(print|make)\w*gloss\w*', 'it has a glossary'),
    (r'LastPage|\\TotPages', 'it uses the total number of pages'),
    (r'\\(tikzexternalize|Opensolutionfile|openout|theendnotes|printendnotes)\b', 'it writes extra files while typesetting'),
    (r'(?<!\\href)(?<!\\url)(?<!\\path)(?<!\\texttt)[{,]\s*"?(\.\./[^{},]*)', 'it uses a file outside its folder that I cannot follow'),
    (r'\\(do)?minitoc\b', 'it uses minitoc'),
    (r'\\includeonly\b', r'\includeonly is active'),
]
# Commands that read files. Files given as ../name are copied next to the parts as texpar-up1/name.
READS = re.compile(r'\\(usepackage|RequirePackage|documentclass|LoadClass|input|subfile|includegraphics|includepdf|'
                   r'graphicspath|lstinputlisting|verbatiminput|VerbatimInput|inputminted)(?![A-Za-z@])')
UP = re.compile(r'texpar-up(\d+)/')
# Whatever prints the date must be compiled again on another day.
DATED = re.compile(r'\\(today|year|month|day|time|currenttime|pdfcreationdate|DTM\w+)(?![A-Za-z@])|\{datetime2?\}')
# counters that never show in the output
HIDDEN = {'Item', 'Hfootnote', 'enumi', 'enumii', 'enumiii', 'enumiv', 'mpfootnote', 'parentequation', 'mdfcountframes'}

DUMP = r'''
\gdef\texpar@say#1{\immediate\write\@mainaux{\string\@gobble{TEXPAR #1}}}%
\gdef\texpar@end{\clearpage\begingroup
  \texpar@say{S \ifdefined\ReadonlyShipoutCounter\the\ReadonlyShipoutCounter\else-1\fi}%
  \def\@elt##1{\texpar@say{C ##1 \the\csname c@##1\endcsname}}\cl@@ckpt
  \def\@elt##1{\texpar@say{R ##1 \detokenize\expandafter\expandafter\expandafter{\csname cl@##1\endcsname}}}\cl@@ckpt
  \texpar@say{M \detokenize\expandafter{\botmark}}%
  \texpar@say{F \expandafter\meaning\csname if@twoside\endcsname\expandafter\meaning\csname if@openright\endcsname}%
  \endgroup}%
'''
# The running heads of the previous part: put them on a page of their own and discard that page.
MARKS = r'''
\ifdefined\DiscardShipoutBox
  \def\texpar@set#1#2{\markboth{\unexpanded{#1}}{\unexpanded{#2}}}\texpar@set%s
  \AddToHookNext{shipout/before}{\DiscardShipoutBox}\thispagestyle{empty}\null\clearpage
  \ifdefined\HyPL@Labels            %% hyperref has counted the discarded page
    \global\let\HyPL@Labels\@empty\global\Hy@abspage=0 \gdef\HyPL@LastType{init}\gdef\HyPL@LastNumber{0}%%
  \fi
\fi
'''
# Counters that only number link targets: start them far apart, so that names differ between parts.
ANCHORS = r'''
\ifdefined\Hy@linkcounter\global\Hy@linkcounter=%d \fi
\def\texpar@set#1{\expandafter\ifx\csname c@#1\endcsname\relax\else\setcounter{#1}{%d}\fi}%%
\texpar@set{Item}\texpar@set{Hfootnote}\texpar@set{thmt@dummyctr}
'''


class NotParallel(Exception):
    pass


def die(msg):
    print(f'texpar: {msg}', file=sys.stderr)
    sys.exit(1)


def digest(*parts):
    h = hashlib.sha1()
    for p in parts:
        h.update((p if isinstance(p, bytes) else str(p).encode('utf-8', 'surrogateescape')) + b'\0')
    return h.hexdigest()


def read(p):
    try:
        return Path(p).read_text(encoding='utf-8', errors='surrogateescape')
    except (FileNotFoundError, IsADirectoryError):
        return ''


def write(p, s):
    Path(p).write_text(s, encoding='utf-8', errors='surrogateescape')


def clone(f, g):
    """Copy f to g unless g is already the same; on a Mac the copy takes no disk space."""
    st = f.stat()
    if g.exists() and (g.stat().st_mtime_ns, g.stat().st_size) == (st.st_mtime_ns, st.st_size):
        return
    if sys.platform != 'darwin' or subprocess.run(['cp', '-cp', f, g], capture_output=True).returncode:
        shutil.copy2(f, g)


def visible(folder):
    """All files below folder, without hidden folders such as .git and .texpar."""
    for root, dirs, names in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d != CACHE)
        yield from (Path(root, n) for n in sorted(names))


# ---- reading LaTeX source ---------------------------------------------------
def mask(text):
    """Blank out comments and verbatim material; every position is kept."""
    def spaces(m):
        return re.sub(r'[^\n]', ' ', m.group(0))
    text = re.sub(r'(\\begin\{(comment|verbatim\*?|Verbatim|lstlisting|minted)\})(.*?)(?=\\end\{\2\})',
                  lambda m: m[1] + re.sub(r'[^\n]', ' ', m[3]), text, flags=re.S)
    text = re.sub(r'\\(?:verb|lstinline)\*?([^\w\s{*])[^\n]*?\1', spaces, text)
    return re.sub(r'(?<!\\)(?:\\\\)*(%[^\n]*)', lambda m: m[0][:m.start(1) - m.start()] + ' ' * len(m[1]), text)


def group(text, i):
    """End of the {...} or [...] that starts at i."""
    close, depth = {'{': '}', '[': ']'}[text[i]], 0
    for m in re.compile(r'\\.|[{}\]]', re.S).finditer(text, i if text[i] == '{' else i + 1):
        t = m.group()
        if t == '{':
            depth += 1
        elif t == '}':
            depth -= 1
            if close == '}' and depth == 0:
                return m.end()
        elif t == ']' and close == ']' and depth == 0:
            return m.end()
    raise NotParallel('unbalanced braces near ' + text[i:i + 30].split('\n')[0])


def arguments(text, i, n):
    """End of the arguments of a declaration with n mandatory arguments."""
    i += text.startswith('*', i)
    while n:
        i = re.compile(r'\s*').match(text, i).end()
        if text[i:i + 1] == '[':
            i = group(text, i)
        elif text[i:i + 1] == '{':
            i, n = group(text, i), n - 1
        else:
            m = re.compile(r'\\[A-Za-z@]+|\\?.', re.S).match(text, i)
            if not m:
                raise NotParallel('cannot read a declaration near ' + text[i - 30:i].strip())
            i, n = m.end(), n - 1
    return i


def declarations(text, where):
    """The declarations in (masked) text that stay in force after it, as (start, end)."""
    found, i, depth, cond = [], 0, 0, 0
    token = re.compile(r'\\[A-Za-z@]+|\\.|[{}]', re.S)
    while m := token.search(text, i):
        t, i = m.group(), m.end()
        c = t[1:]
        if t == '{' or c in ('begin', 'begingroup', 'bgroup'):
            depth += 1
            if c == 'begin':
                i = arguments(text, i, 1)
        elif t == '}' or c in ('end', 'endgroup', 'egroup'):
            depth -= 1
            if c == 'end':
                i = arguments(text, i, 1)
        elif c.startswith('if') and c not in ('iff', 'ifthenelse'):
            cond += 1
        elif c == 'fi':
            cond -= 1
        else:
            start = m.start()
            if text.startswith('*', i) and c + '*' in DECL:
                c += '*'
            if c in ('def', 'gdef', 'edef', 'xdef'):
                end = group(text, text.index('{', i))
            elif c == 'let':
                end = re.compile(r'\s*(\\[A-Za-z@]+|\\.)\s*=?\s*(\\[A-Za-z@]+|\\.|.)', re.S).match(text, i).end()
            elif c == 'global':
                raise NotParallel(rf'\global is used in {where}')
            elif c in ('setcounter', 'addtocounter') and re.match(r'\s*\{(sec|toc)(num)?depth\}', text[i:]):
                end = arguments(text, i, 2)
            elif c in REFUSE:
                end = i
            elif c in DECL:
                end = arguments(text, i, DECL[c])
                if c in ('newtheorem', 'newcounter', 'newtheorem*') and text[end:end + 1] == '[':
                    end = group(text, end)
            elif r := REGISTER.match(text, start):
                end = r.end()
            else:
                continue
            i = end
            if depth and c.rstrip('*') not in GLOBAL:
                continue                        # local to its group
            if depth or cond or c in REFUSE:
                raise NotParallel(rf'\{c} is used in {where}')
            found.append((start, end))
    if where == 'main' and (depth or cond):
        raise NotParallel(r'an \include is inside a group or a condition')
    return found


# ---- the parallel build -----------------------------------------------------
class Doc:
    def __init__(self, main, engine, jobs, extra, cache):
        self.src, self.name, self.jobs, self.extra, self.cache = main.parent, main.stem, jobs, extra, cache
        if Path(engine).name != 'pdflatex':
            raise NotParallel(f'it needs {Path(engine).name}')
        self.tex = engine
        self.outside, self.moved = {}, {}
        raw = self.source(main)
        text = mask(raw)
        m = re.search(r'\\begin\s*\{document\}', text) or die(r'no \begin{document}')
        end = re.search(r'\\end\s*\{document\}', text)
        end = end.start() if end else len(text)
        inc = [i for i in re.finditer(r'\\include\s*\{([^}]+)\}', text) if m.end() <= i.start() < end]
        if not inc:
            raise NotParallel(r'it has no \include lines')
        self.pre, self.units = raw[:m.start()], [i[1].strip() for i in inc]
        if len(set(self.units)) < len(self.units):
            raise NotParallel(r'a file is \include-d twice')
        for u in self.units:
            if not (self.src / f'{u}.tex').is_file():
                raise NotParallel(f'{u}.tex does not exist')

        cuts = [m.end()] + [i.end() for i in inc]
        self.head, self.tail = raw[m.end():inc[0].start()], raw[inc[-1].end():end]
        self.gap = [''] + [raw[a:b.start()] for a, b in zip(cuts[1:], inc[1:])]
        self.line = [raw.count('\n', m.end(), a) for a in [m.end(), *cuts[1:-1]]]
        self.line[0] = raw.count('\n', m.end(), inc[0].start())

        self.collect_files(text)
        # masked text of each part, with \input files expanded, and what it declares
        front = self.expand(mask(self.head), 'main')
        self.text, places = {None: front}, {main.name: text[:m.start()] + front}
        declared, self.replay, self.lead, self.fixed = [], {None: ''}, {}, {}
        declared += [front[a:b] for a, b in declarations(front, 'main')]
        for u, g in zip(self.units, self.gap):
            g, t = self.expand(mask(g), 'main'), self.expand(mask(self.source(self.src / f'{u}.tex')), f'{u}.tex')
            places[main.name] += g
            places[f'{u}.tex'] = t
            self.replay[u] = '%\n'.join(declared) + '%\n'
            dg, dt = declarations(g, 'main'), declarations(t, f'{u}.tex')
            declared += [g[a:b] for a, b in dg] + [t[a:b] for a, b in dt]
            rest = g + t
            for a, b in reversed(dg + [(a + len(g), b + len(g)) for a, b in dt]):
                rest = rest[:a] + rest[b:]
            lead = re.match(r'\s*\\(part|chapter|section)\s*[\[{]', rest)
            self.lead[u], self.text[u] = lead and lead[1], g + t
            self.fixed[u] = set(re.findall(r'\\setcounter\s*\{(\w+)\}', g + t))
            if re.search(r'\\appendix\b', g + t):
                self.fixed[u] |= {'chapter', 'section'}
            if re.search(r'\\(pagenumbering|frontmatter|mainmatter)\b', g + t):
                self.fixed[u].add('page')
        tail = self.expand(mask(self.tail), 'main')
        self.text[self.units[-1]] += tail
        declarations(tail, 'main')

        places[main.name] += tail
        self.by_page = re.search(r'pageref|vref|vpage', ''.join(places.values()), re.I)
        places |= {f.name: mask(self.source(f)) for f in [*self.files, *self.outside]
                   if f.suffix in ('.sty', '.cls') and f.stem in self.pre}
        # \date{\today} in the preamble only matters for the title page, in the front matter
        self.day, setup = time.strftime('%Y-%m-%d'), ''.join(t for f, t in places.items() if f[:-4] not in self.units)
        self.daily = bool(DATED.search(re.sub(r'\\date\s*\{\s*\\today\s*\}', '', setup)))
        for pattern, why in WHOLE:
            for place, t in places.items():
                if found := re.search(pattern, t):
                    raise NotParallel(f'{why} ({found[found.lastindex or 0].strip()} in {place})')
        if re.search(r'\\include\b', ''.join(self.text.values())):
            raise NotParallel(r'\include is used inside another file')

        cache.mkdir(parents=True, exist_ok=True)
        write(cache.parent / '.gitignore', '*\n')   # git ignores the whole folder
        self.state = json.loads(read(cache / 'state.json') or '{}')
        # SyncTeX holds full paths: merge again if the project was moved
        self.at = self.state.pop('at', None)
        self.ran, self.failed, self.synced, self.fmt, self.work = [], [], set(), None, 0.0
        self.common = digest(self.tex, *extra, *(x for f in [*self.files, *self.outside]
                               for x in (os.path.relpath(f, self.src), f.stat().st_mtime_ns)))

    def expand(self, text, where, depth=0):
        def sub(m):
            f = self.src / UP.sub(lambda u: '../' * int(u[1]), m[1].strip())
            f = f if f.is_file() else f.with_name(f.name + '.tex')
            return self.expand(mask(self.source(f)), where, depth + 1) if depth < 9 else ''
        return re.sub(r'\\(?:input|subfile)\s*\{([^}]+)\}', sub, text)

    def source(self, f):
        """The text of a file, with the ../ files that it reads renamed to their copies."""
        if f in self.moved:
            return self.moved[f]
        raw = self.moved[f] = read(f)
        text, edits = mask(raw), []
        if '../' not in text:
            return raw
        for m in READS.finditer(text):
            try:
                end = arguments(text, m.end(), 2 if m[1] == 'inputminted' else 1)
            except NotParallel:
                continue
            for p in re.finditer(r'(?<=[{,\s"])((?:\.\./)+)([^{},"]*)', text[m.start():end]):
                target = self.src / p[0].strip()
                if target.is_dir():
                    names = [g for g in islice(visible(target), 5001) if g.is_file()]
                    if len(names) > 1000:       # not a folder of figures
                        continue
                elif target.is_file():
                    names = [target]
                else:                           # no extension given
                    names = [g for g in target.parent.glob(target.name + '.*') if g.is_file()
                             and g.suffix not in BUILD] if target.parent.is_dir() else []
                n = p[1].count('../')
                for g in names:
                    self.outside[g] = f'texpar-up{n}/' + os.path.relpath(g, self.src / p[1])
                if names:
                    edits.append((m.start() + p.start(), m.start() + p.end(1), f'texpar-up{n}/'))
        for a, b, new in reversed(edits):
            raw = raw[:a] + new + raw[b:]
        self.moved[f] = raw
        for g in list(self.outside):
            if g.suffix in TEXLIKE:
                self.source(g)
        return raw

    def collect_files(self, text):
        """Every file a part may need. Large files only if some source mentions them."""
        found, seen, skip = [], 0, {self.src / f'{u}.tex' for u in self.units}
        for root, dirs, names in os.walk(self.src):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in (CACHE, 'node_modules'))
            seen += len(names)
            if seen > 5000:
                raise NotParallel('its folder has too many files')
            found += [Path(root, n) for n in sorted(names) if not n.startswith('.') and not n.endswith('~')]
        found = [f for f in found if f.suffix not in BUILD and f not in skip
                 and not (f.parent == self.src and f.stem == self.name)]
        source = text + ''.join(self.source(f) for f in [*found, *skip] if f.suffix in TEXLIKE)
        source += ''.join(self.source(f) for f in list(self.outside) if f.suffix in TEXLIKE)
        self.outside = {f: to for f, to in self.outside.items()
                        if f.suffix in TEXLIKE or f.stat().st_size < 200_000 or f.stem in source}
        self.files = [f for f in found if f.suffix in TEXLIKE or f.stat().st_size < 200_000 or f.stem in source]
        if sum(f.stat().st_size for f in [*self.files, *self.outside]) > 100_000_000:
            raise NotParallel('its folder has more than 100 MB of files')

    # ---- one pdflatex process -------------------------------------------
    def workdir(self, u):
        d = self.cache / ('front' if u is None else 'u-' + u.replace('/', '_'))
        return d if d in self.synced else self.sync(d, u)

    def sync(self, d, u=None):
        d.mkdir(parents=True, exist_ok=True)
        self.synced.add(d)
        want = set()
        for f in [*self.files, *self.outside] + ([self.src / f'{u}.tex'] if u else []):
            rel = Path(self.outside[f]) if f in self.outside else f.relative_to(self.src)
            want.add(rel)
            g, st, new = d / rel, f.stat(), None
            if 'texpar-up' in self.moved.get(f, ''):
                new = self.moved[f].encode('utf-8', 'surrogateescape')
            size = len(new) if new else st.st_size
            if not g.exists() or (g.stat().st_mtime_ns, g.stat().st_size) != (st.st_mtime_ns, size):
                g.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, g)
                if new:
                    g.write_bytes(new)
                    os.utime(g, ns=(st.st_atime_ns, st.st_mtime_ns))
        for g in d.rglob('*'):                  # sources deleted from the project
            if g.is_file() and g.suffix in TEXLIKE and g.stem not in (self.name, 'texpar-state') \
                    and g.relative_to(d) not in want:
                g.unlink()
        return d

    def make_format(self):
        """Load the preamble once and save the state of TeX after it."""
        d = self.cache / 'fmt'
        key, made = digest(self.common, self.pre, self.day if self.daily else ''), d / f'{self.name}.fmt'
        if self.state.get('format') != key:
            self.state['format'] = key
            made.unlink(missing_ok=True)
            if re.search(r'filecontents|\\openout|\\pdfmap(file|line)|\\nofiles', self.pre):
                return
            self.sync(d)
            write(d / f'{self.name}.tex', self.pre + '\n\\def\\texparfmt{}\\dump\n')
            for ini in ('-ini', '-initialize'):         # TeX Live, MiKTeX
                t = time.time()
                p = subprocess.run([self.tex, *self.extra, ini, '-interaction=nonstopmode', f'-jobname={self.name}',
                                    '&pdflatex', f'{self.name}.tex'], cwd=d, env=ENV, stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if made.exists():
                    break
            if made.exists() and (p.returncode or errors(read(d / f'{self.name}.log'))):
                made.unlink()                           # let the normal runs show what is wrong
            write(d / 'probe.tex', r'\ifdefined\texparfmt\message{TEXPAR LOADED}\fi\csname @@end\endcsname')
            for use in (f'-fmt=./{made.name}', f'-undump={self.name}', f'&{self.name}') if made.exists() else ():
                (d / 'probe.log').unlink(missing_ok=True)
                self.tex_process(d, use, 'probe.tex')
                if 'TEXPAR LOADED' in read(d / 'probe.log'):
                    self.state['use'] = use
                    print(f'  {"preamble":28s} {time.time() - t:.1f}s', flush=True)
                    break
            else:
                made.unlink(missing_ok=True)
                print('  (the preamble could not be saved as a format: every process loads it again)', flush=True)
        self.fmt = made if made.exists() else None

    def tex_process(self, d, *options):
        subprocess.run([self.tex, *self.extra, '-interaction=nonstopmode', *options], cwd=d, env=ENV,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def run(self, u, job):
        """Compile one part; False if it produced nothing usable."""
        if self.tex_run(u, job, self.fmt):
            return True
        if self.fmt and self.tex_run(u, job, None):     # the format is at fault: do without it
            self.fmt.unlink(missing_ok=True)
            self.fmt = None
            return True
        self.failed.append(u)
        return False

    def tex_run(self, u, job, fmt):
        t, d = time.time(), self.workdir(u)
        start = r'\ifdefined\texparfmt\else\csname @@end\endcsname\fi' + '\n' * self.pre.count('\n') if fmt else self.pre
        write(d / f'{self.name}.tex', start + job['body'])
        write(d / 'texpar-state.tex', job['setup'])
        write(d / f'{self.name}.aux', job['aux'])
        for ext, s in job['lists'].items():
            write(d / f'{self.name}.{ext}', s)
        for ext in ('pdf', 'synctex.gz'):
            (d / f'{self.name}.{ext}').unlink(missing_ok=True)
        if fmt:
            clone(fmt, d / fmt.name)
        self.tex_process(d, '-synctex=1', *([self.state['use']] if fmt else []), f'{self.name}.tex')
        self.ran.append(u)
        aux, empty = read(d / f'{self.name}.aux'), 'No pages of output' in self.log(u)
        if empty:                               # hyperref still leaves a broken PDF behind
            (d / f'{self.name}.pdf').unlink(missing_ok=True)
        self.work += time.time() - t
        if '{TEXPAR S' not in aux or not (empty or (d / f'{self.name}.pdf').exists()):
            return False
        if u:
            aux = aux.replace('\\@input{%s.aux}' % u, read(d / f'{u}.aux'))
        write(d / 'texpar.aux', aux)
        print(f'  {u or "front matter":28s} {time.time() - t:.1f}s', flush=True)
        return True

    def aux(self, u):
        return read(self.workdir(u) / 'texpar.aux')

    def log(self, u):
        return UP.sub(lambda m: '../' * int(m[1]), read(self.workdir(u) / f'{self.name}.log'))

    def labels(self, u):
        return re.findall(r'^\\newlabel\{.*$', self.aux(u), re.M)

    def said(self, u, key):
        return re.findall(r'^\\@gobble\{TEXPAR %s (.*)\}$' % key, self.aux(u), re.M)

    # ---- what each part depends on --------------------------------------
    def lists(self):
        """Table of contents, list of figures, ... of the whole document."""
        found = {}
        for u in [None] + self.units:
            for ext, line in re.findall(r'^\\@writefile\{(\w+)\}\{(.*)\}$', self.aux(u), re.M):
                found[ext] = found.get(ext, '') + line.replace('\\protected@file@percent ', '%') + '\n'
        return found

    def shown(self, labels):
        """The part of the labels that can appear in the text: pages only if something prints them."""
        if self.by_page:
            return labels
        out = []
        for l in labels:                        # \newlabel{name}{{number}{page}...}
            if m := re.match(r'\\newlabel\{[^{}]*\}\{(?=\{)', l):
                i = group(l, m.end())
                l = l[:i] + l[group(l, i):] if l[i:i + 1] == '{' else l
            out.append(l)
        return out

    def job(self, u, body, setup, labels, lists):
        if not re.search(r'tableofcontents|\\listof|\\@starttoc', self.text[u]):
            lists = {}
        s = self.state.get(u or '', {})
        def needed(l):
            name = re.match(r'\\newlabel\{(.*?)(@cref)?\}', l)[1]
            return name in self.text[u] or name in s.get('undefined', ())
        foreign = [l for v, ls in labels.items() if v != u for l in ls if needed(l)]
        aux = '\n'.join(['\\relax', '\\providecommand\\hyper@newdestlabel[2]{}', *foreign, *labels[u], ''])
        return dict(u=u, body=body, setup=setup, aux=aux, lists=lists, key=digest(
            self.common, self.pre, body, setup, self.text[u], read(self.src / f'{u}.tex') if u else '',
            *self.shown(foreign), *sorted(lists.items()),
            self.day if u is None or self.daily or DATED.search(self.text[u]) else ''))

    def record(self, job, **more):
        """Run a job and remember what came out of it."""
        u = job['u']
        old = self.state.setdefault(u or '', {})
        old['key'] = None
        before, t = self.shown(self.labels(u)), time.time()
        if not self.run(u, job):
            return None
        missing = set(re.findall(r"Reference `(.*?)' on page", self.log(u).replace('\n', '')))
        new = dict(more, time=time.time() - t, key=job['key'] if self.shown(self.labels(u)) == before else None,
                   undefined=sorted(missing | set(old.get('undefined', ()))), marks=''.join(self.said(u, 'M')[:1]))
        self.state[u or ''] = new
        return old

    def run_unit(self, job):
        u, text = job['u'], digest(self.text[job['u']])
        old = self.record(job, start=job['start'], text=text)
        if old is None:
            return
        new = self.state[u]
        new['end'] = self.checkpoint(u)
        # a counter that ends the same from two different starts is reset in this file
        fixed = set(old.get('fixed', ())) if old.get('text') == text else set()
        if old.get('text') == text and 'end' in old:
            fixed |= {c for c, v in new['start'].items() if old['start'].get(c, v) != v
                      and old['end'].get(c) == new['end'].get(c)}
        new['fixed'] = sorted(fixed)

    def front(self, labels):
        body = ('\\begin{document}\\input{texpar-state}' + self.head
                + '\\csname texpar@end\\endcsname\n\\end{document}\n')
        job = self.job(None, body, self.setup(None), labels, self.lists())
        if self.state.get('', {}).get('key') != job['key'] and self.record(job) is not None:
            resets = {l.split(' ', 1)[0]: re.findall(r'\\@elt ?\{(.*?)\}', l) for l in self.said(None, 'R')}
            self.state[''].update(end={c: int(v) for c, v in map(str.split, self.said(None, 'C'))},
                                  resets=resets, flags=''.join(self.said(None, 'F')))

    def setup(self, u, replay='', counters={}, marks=None):
        s = replay + '\\edef\\texparcat{\\the\\catcode`\\@}\\makeatletter' + DUMP
        if marks:
            s += MARKS % marks
        if u:
            n = 10_000 * (1 + int(digest(u)[:4], 16))
            s += ANCHORS % (n, n)
        for c, v in sorted(counters.items()):
            s += '\\expandafter\\ifx\\csname c@%s\\endcsname\\relax\\else\\setcounter{%s}{%d}\\fi\n' % (c, c, v)
        return s + '\\catcode`\\@=\\texparcat\\relax\n'

    def chain(self, labels):
        """The job of every unit, given what is known about the units before it."""
        front = self.state.get('', {})
        cur, marks, resets = dict(front.get('end') or {'page': 1}), front.get('marks', ''), front.get('resets', {})
        flags, lists = front.get('flags', ''), self.lists()
        for i, u in enumerate(self.units):
            s, lead = self.state.get(u, {}), self.lead[u]
            known = 'end' in s
            if known and lead and s['start'] is not None and s['end'].get(lead) == s['start'].get(lead):
                lead = None                     # an unnumbered heading resets nothing
            reset, todo = set(), [lead]
            while todo:
                new = set(resets.get(todo.pop(), ())) - reset
                reset |= new
                todo += new
            start = {c: v for c, v in cur.items() if c not in reset and c not in HIDDEN and '@' not in c}
            blank = 'twoside\\iftrue' in flags.replace(' ', '') or flags.startswith('\\iftrue')
            heads = lead not in ('chapter', 'part') or (blank and not flags.endswith('\\iffalse'))
            body = ('\\begin{document}\\input{texpar-state}' + '\n' * self.line[i] + self.gap[i]
                    + '\\include{%s}\\csname texpar@end\\endcsname' % u
                    + (self.tail if u == self.units[-1] else '') + '\n\\end{document}\n')
            job = self.job(u, body, self.setup(u, self.replay[u], start, marks if heads else None), labels, lists)
            yield dict(job, start=start)
            if not known:
                n, m = (len(re.findall(r'\\%s\s*[\[{]' % c, self.text[u])) for c in ('chapter', 'section'))
                cur['chapter' if n else 'section'] = cur.get('chapter' if n else 'section', 0) + (n or m)
            elif s['start'] in (start, None):
                cur = dict(s['end'])
            else:
                fixed = self.fixed[u] | set(s['fixed'])
                cur = {c: v if c in fixed or c not in start else start[c] + v - s['start'].get(c, 0)
                       for c, v in s['end'].items()}
            marks = s.get('marks', '')

    def seed(self):
        """Start from the .aux files that a normal build left in the project."""
        pieces = re.split(r'^\\@input\{(.*?)\.aux\}$', read(self.src / f'{self.name}.aux'), flags=re.M)
        aux = [read(self.src / f'{u}.aux') for u in self.units]
        if pieces[1::2] != self.units or not all('\\@setckpt' in a for a in aux):
            return
        pieces[-3] += pieces[-1] if len(pieces) > 2 else ''
        for u, piece, a in zip([None] + self.units, [pieces[0], *([''] + pieces[2:-1:2])], [''] + aux):
            write(self.workdir(u) / 'texpar.aux', piece + '\n' + a)
            if u:
                self.state[u] = dict(start=None, fixed=[], end=self.checkpoint(u))

    def checkpoint(self, u):
        return {c: int(v) for c, v in re.findall(r'^\\setcounter\{(.*?)\}\{(-?\d+)\}',
                                                 self.aux(u).split('\\@setckpt', 1)[-1], re.M)}

    def build(self):
        parts = [None] + self.units
        if not self.state:
            self.seed()
        seeded = self.units[0] in self.state and '' not in self.state
        for _ in range(8):
            n = len(self.ran)
            labels = {u: self.labels(u) for u in parts}
            if seeded:
                self.make_format()
                self.front(labels)
                labels[None], seeded = self.labels(None), False
            jobs = [j for j in self.chain(labels) if self.state.get(j['u'], {}).get('key') != j['key']]
            jobs.sort(key=lambda j: -self.state.get(j['u'], {}).get('time', len(self.text[j['u']])))
            if jobs and not self.failed:
                self.make_format()
                with ThreadPoolExecutor(self.jobs) as ex:
                    list(ex.map(self.run_unit, jobs))
            if not self.failed:
                self.front({u: self.labels(u) for u in parts})
            if self.failed or len(self.ran) == n:
                break
        else:
            raise NotParallel('its numbering did not settle')
        write(self.cache / 'state.json', json.dumps(dict(self.state, at=str(self.src))))
        self.check_macros()
        if self.failed:
            self.logs()
            die('no PDF from ' + ', '.join(u or 'front matter' for u in self.failed) + '\n' + self.report(self.failed))

    def check_macros(self):
        """An undefined macro that another file uses without complaint is defined over there."""
        def undefined(u):
            blocks = re.findall(r'^! Undefined control sequence\.\n(.*?^l\.\d+[^\n]*)', self.log(u), re.M | re.S)
            return {m[-1] for b in blocks if (m := re.findall(r'(\\[A-Za-z@]+)[ \t]*$', b, re.M))}
        bad = {u: undefined(u) for u in [None] + self.units}
        for u, names in bad.items():
            for v in self.units:
                for c in names - bad[v] if v != u else ():
                    if re.search(r'[\\{]' + c[1:] + r'(?![A-Za-z@])', self.text[v]):
                        raise NotParallel(f'{c} is used in {u or "main"}.tex but defined in {v}.tex')

    # ---- merging --------------------------------------------------------
    def parts(self):
        ds = [self.workdir(u) for u in [None] + self.units]
        return [d for d in ds if (d / f'{self.name}.pdf').exists()]

    def report(self, units):                    # identical errors are printed once
        seen = {}
        for u in units:
            if e := errors(self.log(u)):
                seen.setdefault(e, '\n'.join(f'{u or self.name}: {x}' for x in e.split('\n\n')))
        return '\n'.join(seen.values())

    def logs(self):
        logs = [self.log(u) for u in [None] + self.units]
        # links to other parts are resolved in merge_pdf
        logs = [re.sub(r'pdfTeX warning \(dest\): name\{[^}]*\}[^}]*?fixed\s*one', '', l) for l in logs]
        write(self.src / f'{self.name}.log', '\n'.join(logs))

    def merge_pdf(self):
        out, first, dests, owner, marks, numbers = pikepdf.Pdf.new(), [], {}, [], [], []
        pdfs = [pikepdf.open(d / f'{self.name}.pdf') for d in self.parts()]
        for d, pdf in zip(self.parts(), pdfs):
            base, own = len(out.pages), {}
            first.append(base)
            u = next((u for u in self.units if self.workdir(u) == d), None)
            shipped = int((self.said(u, 'S') or ['-1'])[0])
            if u != self.units[-1] and shipped not in (-1, len(pdf.pages)):
                raise NotParallel(r'something is typeset at \end{document}')
            missing = set(re.findall(r'name\{([^{}]*)\} has been referenced but does not exist',
                                     self.log(u).replace('\n', '')))
            index = {p.objgen: n for n, p in enumerate(pdf.pages)}
            if '/Names' in pdf.Root and '/Dests' in pdf.Root.Names:
                for name, v in pikepdf.NameTree(pdf.Root.Names.Dests).items():
                    v = v.D if isinstance(v, Dictionary) else v
                    if name not in missing:
                        own[name] = (base + index[v[0].objgen], [x if isinstance(x, Name) else
                                     (None if x is None else float(x)) for x in list(v)[1:]])
                        dests.setdefault(name, own[name])
            if '/PageLabels' in pdf.Root:
                for n, v in pikepdf.NumberTree(pdf.Root.PageLabels).items():
                    numbers += [base + int(n), Dictionary({k: x if isinstance(x, Name) else str(x)
                                if isinstance(x, pikepdf.String) else int(x) for k, x in v.items()})]
            else:                               # hyperref leaves out the trivial case 1, 2, 3, ...
                numbers += [base, Dictionary(S=Name.D)]
            out.pages.extend(pdf.pages)
            owner += [own] * len(pdf.pages)
            entries = re.findall(r'^\\BOOKMARK \[(-?\d+)\]\[.*?\]\{(.*?)\}\{(.*?)\}\{.*?\}%',
                                 read(d / f'{self.name}.out'), re.M)
            marks += [(int(l), t, own.get(n)) for l, n, t in entries] or self.outline(pdf, own)
        for page, own in zip(out.pages, owner):
            for a in page.obj.get('/Annots', []):
                act = a.get('/A')
                if act is not None and act.get('/S') == Name.GoTo and isinstance(act.D, pikepdf.String):
                    hit = own.get(str(act.D)) or dests.get(str(act.D))
                    if hit:
                        act.D = Array([out.pages[hit[0]].obj, *hit[1]])
        with out.open_outline() as o:
            stack = []
            for level, title, dest in marks:
                if not dest:
                    continue
                raw = re.sub(r'\\(\d{3})|\\(.)', lambda m: chr(int(m[1], 8)) if m[1] else m[2], title)
                if raw[:2] == '\xfe\xff':
                    raw = raw[2:].encode('latin-1', 'replace').decode('utf-16-be', 'replace')
                item = OutlineItem(raw, Array([out.pages[dest[0]].obj, *dest[1]]))
                item.is_closed = True
                while stack and stack[-1][0] >= level:
                    stack.pop()
                (stack[-1][1].children if stack else o.root).append(item)
                stack.append((level, item))
        if marks:
            out.Root.PageMode = Name.UseOutlines
        if any('/PageLabels' in p.Root for p in pdfs):
            out.Root.PageLabels = Dictionary(Nums=Array(numbers))
        for k, v in pdfs[0].docinfo.items():
            out.docinfo[k] = str(v)
        out.save(self.cache / 'merged.pdf')
        shutil.copyfile(self.cache / 'merged.pdf', self.src / f'{self.name}.pdf')
        return first, len(out.pages)

    @staticmethod
    def outline(pdf, own):                      # for packages that do not write an .out file
        def walk(items, level):
            for i in items:
                d = i.destination if i.destination is not None else i.action.D if i.action is not None else None
                yield level, i.title.replace('\\', r'\\'), own.get(str(d)) if isinstance(d, (pikepdf.String, str)) else None
                yield from walk(i.children, level + 1)
        with pdf.open_outline() as o:
            return list(walk(o.root, 0))

    def synctex_part(self, k, d, shift):
        """Rewrite one SyncTeX file: file tags become unique (tag 1, the main file,
        is shared by all parts) and pages are shifted."""
        def tag(n):
            return 1 if int(n) == 1 else int(n) + 1000 * k
        side = d / 'synctex.part'
        key = f'{self.src} {k} {shift} {(d / f"{self.name}.synctex.gz").stat().st_mtime_ns}\n'
        old = read(side)
        if old.startswith(key):
            return old[len(key):]
        s = gzip.open(d / f'{self.name}.synctex.gz', 'rt', encoding='utf-8', errors='surrogateescape').read()
        s = s[:s.find('\nPostamble:') + 1]
        s = re.sub(r'^(?:SyncTeX Version|Output|Magnification|Unit|X Offset|Y Offset|Content):.*\n|^!.*\n', '', s, flags=re.M)
        s = re.sub(r'^([\[(hvxkgr$<f])(\d+)', lambda m: f'{m[1]}{tag(m[2])}', s, flags=re.M)
        s = re.sub(r'^([{}])(\d+)', lambda m: f'{m[1]}{int(m[2]) + shift}', s, flags=re.M)
        here = f'/{CACHE}/{self.name}/{d.name}/'     # the project may have been moved since

        def inp(m):
            p = m[2]
            if here in p:
                p = UP.sub(lambda m: '../' * int(m[1]), os.path.normpath(p.split(here)[-1]))
                p = os.path.normpath(self.src / p)
            return f'Input:{tag(m[1])}:{p}'
        s = re.sub(r'^Input:(\d+):(.*)$', inp, s, flags=re.M)
        write(side, key + s)
        return s

    def merge_synctex(self, first):
        parts = [self.synctex_part(k, d, first[k]) for k, d in enumerate(self.parts())]
        head = [''.join(l + '\n' for l in p[:p.find('\n{')].split('\n') if l) for p in parts]
        body = [p[p.find('\n{') + 1:] for p in parts]
        head = dict.fromkeys(l for h in head for l in h.splitlines(True))
        s = ('SyncTeX Version:1\n' + ''.join(head) + 'Output:pdf\nMagnification:1000\nUnit:1\nX Offset:0\nY Offset:0\n'
             'Content:\n' + ''.join(body))
        s += 'Postamble:\nCount:%d\nPost scriptum:\n' % s.count('\n')
        with gzip.open(self.src / f'{self.name}.synctex.gz', 'wb', compresslevel=1) as f:
            f.write(s.encode('utf-8', 'surrogateescape'))


# ---- the normal build -------------------------------------------------------
def errors(log):
    return '\n\n'.join(re.findall(r'^(!.*(?:\n(?!!).*?)*?\nl\.\d+.*|! .*)', log, re.M))


def tool(name):
    return shutil.which(name, path=PATH) or die(f'{name} not found')


def find_engine(main):
    raw = read(main)
    m = re.search(r'^%\s*!\s*TeX\s+(?:TS-)?program\s*=\s*(pdflatex|xelatex|lualatex)', raw, re.M | re.I)
    pre = mask(raw).split(r'\begin{document}')[0]
    if m:
        return tool(m[1].lower())
    if re.search(r'\\directlua|\{lua[a-z-]+\}', pre):
        return tool('lualatex')
    return tool('xelatex' if re.search(r'\{(fontspec|unicode-math|polyglossia|xeCJK)\}', pre) else 'pdflatex')


def normal_build(main, engine, extra, cache):
    src, name, done = main.parent, main.stem, json.loads(read(cache / 'tools.json') or '{}')
    problems = {}

    def run(*cmd):
        return subprocess.run(cmd, cwd=src, env=ENV, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors='replace')

    def auxfiles():
        aux = read(src / f'{name}.aux')
        return [aux] + [read(src / f) for f in re.findall(r'\\@input\{(.*?)\}', aux)]

    def snapshot():
        return digest(*auxfiles(), *(read(src / f'{name}.{e}') for e in ('toc', 'lof', 'lot', 'out', 'bbl', 'ind')))

    def once(cmd, *inputs):                     # run a tool only when its input changed
        key = digest(*inputs)
        made = src / f'{name}.{"ind" if cmd[0] == "makeindex" else "bbl"}'
        if done.get(cmd[0]) != key or not made.exists():
            p = run(tool(cmd[0]), *cmd[1:])
            done[cmd[0]] = key if p.returncode == 0 else None
            if p.returncode:
                problems[cmd[0]] = f'{cmd[0]} reported a problem:\n' + (p.stdout + p.stderr).strip()[-800:]
            else:
                problems.pop(cmd[0], None)

    pdf, start = src / f'{name}.pdf', time.time() - 1
    for n in range(1, 6):
        before = snapshot()
        run(engine, *extra, '-synctex=1', '-interaction=nonstopmode', main.name)
        if not pdf.exists() or pdf.stat().st_mtime < start:
            die('no PDF\n' + errors(read(src / f'{name}.log')))
        bibs = [f.stat().st_mtime_ns for f in visible(src) if f.suffix == '.bib'] if n == 1 else bibs
        cites = re.findall(r'^\\(?:citation|bibdata|bibstyle)\{.*', '\n'.join(auxfiles()), re.M)
        bcf, idx = src / f'{name}.bcf', src / f'{name}.idx'
        if bcf.exists() and bcf.stat().st_mtime >= start:
            once(['biber', name], read(bcf), *bibs)
        elif any(c.startswith('\\bibdata') for c in cites):
            once(['bibtex', name], *cites, *bibs)
        if idx.exists() and idx.stat().st_mtime >= start:
            once(['makeindex', name], read(idx))
        if snapshot() == before:
            break
    if done:
        cache.mkdir(parents=True, exist_ok=True)
        write(cache.parent / '.gitignore', '*\n')
        write(cache / 'tools.json', json.dumps(done))
    return n, '\n'.join(problems.values())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('main')
    ap.add_argument('-j', type=int, default=os.cpu_count(), help='number of processes')
    ap.add_argument('--clean', action='store_true', help='forget earlier results and rebuild everything')
    a, extra = ap.parse_known_args()
    t, path = time.time(), Path(a.main).resolve()
    if not path.exists():
        die(f'{path} not found')
    cache = path.parent / CACHE / path.stem
    if a.clean:
        shutil.rmtree(cache, ignore_errors=True)
    engine, refused, doc = find_engine(path), cache / 'refused.txt', None
    try:
        if refused.exists():
            raise NotParallel(read(refused))
        doc = Doc(path, engine, a.j, extra, cache)
        doc.build()
        if doc.ran or doc.at != str(doc.src) or not (doc.src / f'{doc.name}.pdf').exists():
            first, pages = doc.merge_pdf()
            doc.merge_synctex(first)
            doc.logs()
            print(f'{pages} pages, {len(doc.ran)} pdflatex runs ({doc.work:.0f}s of work on {a.j} processes), '
                  f'{time.time() - t:.1f}s')
        else:
            print('nothing changed')
        errs = doc.report([None] + doc.units)
    except NotParallel as e:
        if doc:                                 # found out by building: do not try again every time
            write(refused, f'{e} (--clean to retry)' if '--clean' not in str(e) else str(e))
        print(f'normal build, because {e}', flush=True)
        n, problems = normal_build(path, engine, extra, cache)
        print(f'{n} {Path(engine).name} runs, {time.time() - t:.1f}s')
        errs = '\n'.join(filter(None, [problems, errors(read(path.with_suffix('.log')))]))
    if errs:
        print(errs)


if __name__ == '__main__':
    main()
