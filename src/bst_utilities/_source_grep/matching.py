"""Filename glob matching and inclusion/exclusion rules."""

from __future__ import annotations

import os
import re


def _normalize_glob_pattern(pattern) -> str:
    p = str(pattern).replace(os.sep, "/")

    while p.startswith("./"):
        p = p[2:]

    p = p.lstrip("/")

    while p.endswith("/"):
        p = p[:-1]

    return p


def _compile_glob(pattern: str):
    normalized = _normalize_glob_pattern(pattern)

    cached = _GLOB_REGEX_CACHE.get(normalized)
    if cached is not None:
        return cached, normalized

    parts = []
    i = 0
    n = len(normalized)

    while i < n:
        c = normalized[i]

        if c == "*":
            if i + 1 < n and normalized[i + 1] == "*":
                if i + 2 < n and normalized[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
                continue

            parts.append("[^/]*")
            i += 1

        elif c == "?":
            parts.append("[^/]")
            i += 1

        elif c == "[":
            j = i + 1

            if j < n and normalized[j] in "!^":
                j += 1

            if j < n and normalized[j] == "]":
                j += 1

            while j < n and normalized[j] != "]":
                j += 1

            if j >= n:
                parts.append(re.escape("["))
                i += 1
            else:
                inner = normalized[i + 1 : j]
                if inner[:1] in ("!", "^"):
                    # Like `*` and `?`, a negated class stays in its component.
                    inner = "^/" + inner[1:]

                # Unescaped, a nested "[" makes re warn about future set syntax.
                parts.append("[" + inner.replace("[", "\\[") + "]")
                i = j + 1

        else:
            parts.append(re.escape(c))
            i += 1

    try:
        regex = re.compile("^" + "".join(parts) + r"\Z", re.DOTALL)
    except re.error:
        regex = re.compile("^" + re.escape(normalized) + r"\Z", re.DOTALL)

    _GLOB_REGEX_CACHE[normalized] = regex
    return regex, normalized


def make_find_matcher(pattern: str):
    """
    Build a fast matcher for --find.

    Special-cases common patterns like:
        *.psl
        foo.psl
        foo*
    """
    alternatives = expand_braces(pattern)
    if alternatives is not None and len(alternatives) > 1:
        matchers = [make_find_matcher(p) for p in alternatives]
        return lambda path: any(m(path) for m in matchers)
    if alternatives:
        pattern = alternatives[0]

    normalized = _normalize_glob_pattern(pattern)

    if not normalized:
        return lambda _path: False

    # A leading slash anchors even a single component at the tree root.
    has_slash = "/" in normalized or pattern.startswith(("/", "./"))

    # Fast exact basename match: foo.psl
    if not has_slash and not any(ch in normalized for ch in "*?["):
        return lambda path: path.rsplit("/", 1)[-1] == normalized

    # Fast suffix match: *.psl
    if (
        not has_slash
        and normalized.startswith("*")
        and normalized.count("*") == 1
        and "?" not in normalized
        and "[" not in normalized
    ):
        suffix = normalized[1:]
        return lambda path: path.endswith(suffix)

    # Fast prefix match: foo*
    if (
        not has_slash
        and normalized.endswith("*")
        and normalized.count("*") == 1
        and "?" not in normalized
        and "[" not in normalized
    ):
        prefix = normalized[:-1]
        return lambda path: path.rsplit("/", 1)[-1].startswith(prefix)

    regex, normalized = _compile_glob(pattern)

    if has_slash:
        return lambda path: bool(regex.match(path))

    return lambda path: bool(regex.match(path.rsplit("/", 1)[-1]))


def split_globs(args):
    """(includes, excludes) without `!`: a negated --glob is an exclude."""
    includes = [g for g in args.glob if not g.startswith("!")]
    excludes = [g[1:] for g in args.glob if g.startswith("!")]
    excludes += [g.removeprefix("!") for g in args.exclude]
    return includes, excludes


def _make_exclude_matcher(excludes):
    """Whether a path or one of its ancestors is excluded; `dir/` matches ancestors only."""
    matchers = [(make_find_matcher(g), g.endswith("/")) for g in excludes]

    def excluded(path, parts):
        ancestors = ["/".join(parts[:i]) for i in range(1, len(parts))]
        return any(
            any(m(p) for p in ancestors) or (not directory_only and m(path))
            for m, directory_only in matchers
        )

    return excluded


def make_path_filter(args):
    """Shared filename filtering for CAS and FUSE; excludes win."""
    find = make_find_matcher(args.find.lower() if args.ignore_case else args.find)
    include_globs, exclude_globs = split_globs(args)
    includes = [make_find_matcher(g) for g in include_globs]
    excluded = _make_exclude_matcher(exclude_globs)

    def accepted(path):
        parts = path.split("/")
        return (
            ".git" not in parts
            and find(path.lower() if args.ignore_case else path)
            and (not includes or any(m(path) for m in includes))
            and not (exclude_globs and excluded(path, parts))
        )

    return accepted


def make_content_filter(args):
    """
    The --glob/--exclude rules rg applies to content search, as a path filter.

    Equal to rg's own evaluation for globs that content_glob_problem()
    accepts; `.git` entries are excluded like the FUSE backend's `!**/.git/**`.
    """
    include_globs, exclude_globs = split_globs(args)
    includes = [make_find_matcher(g) for g in include_globs]
    excluded = _make_exclude_matcher(exclude_globs)

    def accepted(path):
        parts = path.split("/")
        if ".git" in parts[:-1]:
            return False
        if includes and not any(m(path) for m in includes):
            return False
        return not (exclude_globs and excluded(path, parts))

    return accepted


_GLOB_CLASS = re.compile(r"\[[!^]?[^\]]*\]")


def _mask_classes(pattern):
    """`pattern` with every character class blanked, at unchanged positions."""
    return _GLOB_CLASS.sub(lambda m: "x" * len(m.group()), pattern)


def expand_braces(pattern):
    """
    The patterns `{a,b}` groups stand for, [pattern] without any, or None for
    groups this module does not read like rg: nested or unbalanced ones, an
    empty alternative, or a slash inside a group.
    """
    masked = _mask_classes(pattern)
    start = masked.find("{")
    if start < 0:
        return None if "}" in masked else [pattern]
    end = masked.find("}", start)
    group = masked[start + 1 : end]
    if end < 0 or "}" in masked[:start] or "{" in group or "/" in group:
        return None
    tails = expand_braces(pattern[end + 1 :])
    if tails is None:
        return None
    alternatives = []
    position = start + 1
    for length in map(len, group.split(",")):
        if not length:
            return None
        alternatives.append(pattern[position : position + length])
        position += length + 1
    return [pattern[:start] + a + tail for a in alternatives for tail in tails]


def glob_problem(pattern, *, exclude=False):
    """
    Why this module cannot evaluate a glob (without its `!`), or None.

    What passes is evaluated like rg, except that a negated class never matches
    `/` here (see content_glob_problem()): `*`, `?`, `**` as a whole path
    component, plain character classes, `{a,b}`, a leading `/`, and in
    excludes a trailing `/` for directories only.
    """
    if "\\" in pattern:
        return "backslash escapes are not supported; use a class such as [*] for a literal"
    if pattern.startswith("!"):
        return "a leading ! is not supported here"
    if pattern.endswith("/") and not exclude:
        return "a trailing / matches directories, but only files are searched; use DIR/**"
    if pattern and not pattern.strip("/"):
        return "it names no file"
    if not _plain_classes(pattern):
        return "unsupported or malformed character class"
    alternatives = expand_braces(pattern)
    if alternatives is None:
        return "nested, unbalanced or empty {} alternatives, or a / inside them"
    if _partial_double_star(pattern) or any(
        p.count("**") != pattern.count("**") for p in alternatives
    ):
        return "** must be a whole path component"
    return None


def find_glob_problem(args):
    """The first filename-search glob that cannot be evaluated, as a message, or None."""
    checks = [("--find", args.find, args.find, False)]
    checks += [("--glob", g, g.removeprefix("!"), g.startswith("!")) for g in args.glob]
    checks += [("--exclude", g, g.removeprefix("!"), True) for g in args.exclude]
    for option, given, pattern, exclude in checks:
        problem = glob_problem(pattern, exclude=exclude)
        if problem is not None:
            return f"{option} {given!r}: {problem}"
    return None


_INNER_NEGATED_CLASS = re.compile(r"[^/]\[[!^]")


def content_glob_problem(args):
    """
    The first content-search glob that this module does not evaluate exactly
    like rg, as a message, or None.

    Beyond glob_problem(): rg lets the last matching glob win, so a negated
    --glob equals an exclude only after every plain one; it does not read a
    leading `./` as the tree root; and it lets a negated class match `/`, which
    only cannot happen at the start of a component.
    """
    negated = [g.startswith("!") for g in args.glob]
    if negated != sorted(negated):
        plain = args.glob[len(negated) - 1 - negated[::-1].index(False)]
        return f"--glob {plain!r}: put it before every negated --glob, or use --exclude for those"
    checks = [("--glob", g, g.removeprefix("!"), g.startswith("!")) for g in args.glob]
    checks += [("--exclude", g, g.removeprefix("!"), True) for g in args.exclude]
    for option, given, pattern, exclude in checks:
        problem = glob_problem(pattern, exclude=exclude)
        if problem is None and pattern.startswith("./"):
            problem = "a leading ./ matches nothing; start with / for the top of the tree"
        if problem is None and any(_INNER_NEGATED_CLASS.search(p) for p in expand_braces(pattern)):
            problem = (
                "a negated class is only supported at the start of a path component; "
                "match more widely and use --exclude"
            )
        if problem is not None:
            return f"{option} {given!r}: {problem}"
    return None


# `*`, `?`, `[`, `{` and `}` are literal inside a class, the way to quote them.
_CLASS_ITEM = re.compile(r"[A-Za-z0-9_.](?:-[A-Za-z0-9_.])?|[*?{}\[+@=%#~ ]")


def _plain_classes(pattern):
    """
    Whether every `[...]` is a class this matcher and rg read the same way:
    an optional `!`/`^`, then plain characters or ascending ranges of letters,
    digits, `_` and `.`. rg rejects an unclosed class or a descending range, which
    this matcher would read literally, and treats `]`, `-`, `/` and POSIX
    classes in its own way; those are refused.
    """
    i = 0
    while True:
        i = pattern.find("[", i)
        if i < 0:
            return True
        end = pattern.find("]", i + 1)
        if end < 0:
            return False
        body = pattern[i + 1 : end]
        if body[:1] in ("!", "^"):
            body = body[1:]
        if not body:
            return False
        for item in _CLASS_ITEM.finditer(body):
            text = item.group()
            if len(text) == 3 and text[0] > text[2]:
                return False
        if "".join(m.group() for m in _CLASS_ITEM.finditer(body)) != body:
            return False
        i = end + 1


def _partial_double_star(pattern):
    """
    `**` inside a component (`a**/*.c`, `x/**y`). rg treats only a whole
    `**` component as crossing directories; this matcher would let it match
    `/` too.
    """
    return any("**" in part and part != "**" for part in pattern.split("/"))


_GLOB_REGEX_CACHE = {}
