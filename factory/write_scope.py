"""The contract's `## Write scope`, read by ONE function for the dispatcher and the job's collect step.

No Markdown is recognised. A scope is valid only when every line of the section is one we can name; any other
line refuses the whole issue (no partial grant list, ever). The grammar:

- The description holds exactly one line that looks like a `Write scope` heading (any level, any indent, in a
  fence or not), and that line is the column-0 `## Write scope`, outside any code fence. Fence state is read on the
  lines before it (fences()): a MARKER line starts, after spaces and tabs, with exactly three backticks or exactly
  three tildes; a fourth such character refuses the issue, and so does three backticks or tildes anywhere else in a
  line. A marker opens a fence of its character when none is open; an open fence is closed only by a line that is,
  stripped, exactly the same three characters; any other marker inside it changes nothing. The section runs from it
  to the next line that starts with one to six `#` and a space or tab, or to the end of the description.
- The description contains no `<!--` anywhere.
- Each line of the section (trailing spaces and tabs ignored; CRLF and CR are line ends) is one of: blank; the
  `Repo: <owner>/<name>` line, as the first non-blank line only; or a GRANT: optional indentation, one list
  marker (`- `, `* ` or `+ `), then one path pattern of the characters A-Za-z0-9_./-*?[] holding a letter or digit,
  optionally in one pair of backticks, or exactly a backticked double star (every path). A pattern ending in `/`
  with a wildcard or bracket before it refuses the issue (a wildcard directory grant is written with `/**`). After the pattern, one
  space and one parenthetical note `( ... )` with no parenthesis inside may follow, inside or after the backticks
  (an issue was filed with the note inside them). The note is NOT enforced by the job: the pattern grants the whole
  path; the note is for the worker and the reviewer.
- An absolute pattern, or one with a `..` component, refuses the issue. A leading `./` is dropped.

`repo` is read once the single column-0 heading is found and is returned on every refusal after that point, so an
active issue stays routed to its poller; `refusal` alone decides whether work may start or be pushed.

match(path, pattern) is the collect step's test of one changed path against one granted pattern: `*` is one path
segment's characters, `?` one character, `**` any run of characters across segments; `[`, `]` are literal. A
pattern ending in `/**` or `/` with no wildcard before it is a directory prefix (parse() refuses a wildcard one
ending in `/`); any other pattern, a bare literal
included, is matched whole (`docs` grants the path `docs` only, never docs/x.txt).

stub_line(description) is the contract's canary directive: the first `factory-stub:` line at column 0 outside any
fence, read with the same fence state; no line counts from one fences() refuses on (the real agent runs).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# A declaration line, not a mention: at column 0 (no leading space or tab), an optional list marker / checkbox /
# bold, then the token. An indented line is never a declaration (it may be a quote, a list item or code).
LINE_HEAD = r"^(?:[-*+][ \t]+)?(?:\[[ xX]\][ \t]+)?(?:\*\*)?`?"
REPO_RE = re.compile(LINE_HEAD + r"Repo:(?:\*\*)?[ \t]*`?([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)`?", re.M)

_HEADING_RE = re.compile(r"##[ \t]+write scope[ \t]*#*", re.I)                    # the section's own heading
_HEADING_LIKE_RE = re.compile(r"[ \t>*+-]*#{1,6}[ \t]*write[ \t]+scope[ \t#]*", re.I)  # counted, never used
_END_RE = re.compile(r"#{1,6}[ \t]")
_PAT = r"[A-Za-z0-9_./*?\[\]-]+"
_NOTE = r"\([^()]*\)"
_GRANT_RE = re.compile(r"[ \t]*[-*+] (?:`(?P<star>\*\*)`(?: " + _NOTE + r")?"
                       r"|`(?P<q1>" + _PAT + r")(?: " + _NOTE + r")?`"
                       r"|`(?P<q2>" + _PAT + r")`(?: " + _NOTE + r")?"
                       r"|(?P<bare>" + _PAT + r")(?: " + _NOTE + r")?)")


@dataclass(frozen=True)
class Scope:
    patterns: list[str] = field(default_factory=list)
    repo: str = ""                  # the Repo: line's owner/name, "" when the section has none
    refusal: str | None = None      # None, or the rule the description breaks
    line: str = ""                  # the offending line, "" when the rule is about the whole description
    kind: str = ""                  # "" (valid), "missing" (no heading), "description" (the whole text), "line"


def shown(line: str, limit: int = 200) -> str:
    """A line fit to quote back: control and format characters removed, at most `limit` characters."""
    return "".join(c for c in line if not unicodedata.category(c).startswith("C"))[:limit]


_FENCE_CHARS = ("`", "~")


def fences(lines: list[str]):
    """(index, inside a fence, refusal or None) per line, stopping after the first refusal. `inside` is the state
    the line is read in: a marker line that opens a fence is outside, the line that closes it is inside."""
    open_c = None
    for i, ln in enumerate(lines):
        body = ln.lstrip(" \t")
        c = next((c for c in _FENCE_CHARS if body.startswith(c * 3)), None)
        if c and body[3:4] == c:
            yield i, open_c is not None, "a fence longer than three characters"
            return
        if "```" in (body[3:] if c else ln) or "~~~" in (body[3:] if c else ln):
            yield i, open_c is not None, "a fence marker inside a line"
            return
        yield i, open_c is not None, None
        if open_c is None and c:
            open_c = c
        elif open_c is not None and ln.strip(" \t") == open_c * 3:
            open_c = None


def stub_line(description: str | None) -> str | None:
    """The first `factory-stub:` line at column 0 outside any code fence (trailing spaces and tabs dropped), or
    None. Nothing counts from the first line fences() refuses on: an unreadable fence never picks a stub."""
    lines = re.split(r"\r\n|\r|\n", description or "")
    for i, inside, why in fences(lines):
        if why:
            return None
        if not inside and lines[i].startswith("factory-stub:"):
            return lines[i].rstrip(" \t")
    return None


def parse(description: str | None) -> Scope:
    lines = re.split(r"\r\n|\r|\n", description or "")
    like = [i for i, ln in enumerate(lines) if _HEADING_LIKE_RE.fullmatch(ln)]
    if not like:
        return Scope(refusal="no ## Write scope section", kind="missing")
    if len(like) > 1:
        return Scope(refusal=f"{len(like)} Write scope headings (fenced or indented ones count)",
                     line=lines[like[1]], kind="description")
    if not _HEADING_RE.fullmatch(lines[like[0]]):
        return Scope(refusal="the Write scope heading is not a column-0 `## Write scope`", line=lines[like[0]],
                     kind="description")
    for i, inside, why in fences(lines[:like[0] + 1]):
        if why:
            return Scope(refusal=why, line=lines[i], kind="description")
        if i == like[0] and inside:
            return Scope(refusal="the Write scope heading is inside a code fence", line=lines[i], kind="description")
    section = []
    for ln in lines[like[0] + 1:]:
        if _END_RE.match(ln):
            break
        section.append(ln.rstrip(" \t"))
    first = next((ln for ln in section if ln), "")
    repo = m[1] if (m := REPO_RE.fullmatch(first)) else ""
    # from here on every refusal carries the repo: routing (which poller reconciles the issue) is not a grant
    if "<!--" in (description or ""):
        return Scope(repo=repo, refusal="the description contains an HTML comment (`<!--`)",
                     line=next(ln for ln in lines if "<!--" in ln), kind="description")
    pats, seen_first = [], False
    for ln in section:
        if not ln:
            continue
        if not seen_first:
            seen_first = True
            if repo:
                continue
        g = _GRANT_RE.fullmatch(ln)
        if not g:
            return Scope(repo=repo, refusal="a Write scope line is not blank, the first-line Repo: line, or one "
                         "list-marker path entry", line=ln, kind="line")
        if g["star"]:
            pats.append("**")
            continue
        p = g["q1"] or g["q2"] or g["bare"]
        if not re.search(r"[A-Za-z0-9]", p):
            return Scope(repo=repo, refusal="a Write scope pattern has no letter or digit", line=ln, kind="line")
        p = p[2:] if p.startswith("./") else p
        if p.endswith("/") and re.search(r"[*?\[\]]", p):
            return Scope(repo=repo, refusal="a Write scope pattern ends in `/` after a wildcard: write a wildcard "
                         "directory grant with /**", line=ln, kind="line")
        if p.startswith("/") or ".." in p.split("/"):
            return Scope(repo=repo, refusal="a Write scope pattern is absolute or has a `..` component", line=ln,
                         kind="line")
        pats.append(p)
    return Scope(patterns=pats, repo=repo)


def match(path: str, pat: str) -> bool:
    """Does the changed `path` fall under the granted pattern `pat` (one of parse().patterns)?"""
    if pat.endswith("/") and not re.search(r"[*?\[\]]", pat):   # a literal directory only
        pat += "**"
    if pat.endswith("/**") and not re.search(r"[*?\[\]]", pat[:-3]):
        return path.startswith(pat[:-2])
    if "*" in pat or "?" in pat:
        rx = re.sub(r"\\\*\\\*|\\\*|\\\?", lambda m: {"\\*\\*": ".*", "\\*": "[^/]*", "\\?": "[^/]"}[m[0]],
                    re.escape(pat))
        return re.fullmatch(rx, path, re.S) is not None   # re.S: `**` spans a newline git allows in a name
    return path == pat
