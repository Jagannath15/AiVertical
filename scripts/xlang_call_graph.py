"""Stdlib regex-based, best-effort caller index for non-Python languages.

The non-Python counterpart to scripts/call_graph.py, for the same purpose:
advisory "who calls the function this PR changed" hints in the AI review
prompt. Same stance too - deliberately over-inclusive (calls are matched by
bare name within one language family, so `obj.run()` matches every `run`),
symbol-only output (file paths + function names, never source), and no
third-party dependency: the Phase 3 design rules one out for this piece,
since it runs in the Jenkins PR pipeline next to live credentials.

Known blind spots, accepted for advisory context: definitions/calls inside
string literals or block comments may be picked up or missed; a function's
"enclosing" scope is the nearest preceding definition in the file (there is
no end-of-function tracking); Ruby calls without parentheses or a receiver
are not seen; C/C++ and shell are not indexed.
"""
import bisect
import os
import re

MAX_FILE_BYTES = 512 * 1024
_SKIP_DIRS = {"node_modules", "vendor", "dist", "build", "target", "__pycache__"}

# Control-flow words that look like `name(` - never a definition or a call.
_CONTROL = {
    "if", "for", "while", "switch", "catch", "return", "new", "else", "do", "try",
    "throw", "case", "in", "of", "typeof", "delete", "await", "yield", "instanceof",
    "sizeof", "foreach", "using", "lock", "fixed", "checked", "unchecked",
    "synchronized", "assert", "elsif", "unless", "until", "and", "or", "not",
    "function", "func", "def", "end", "import", "export", "default", "super",
    "this", "constructor", "go", "defer", "select", "range",
}
# Per-family built-ins/operators: skipped as CALL names only (a PHP method
# may legitimately be named `make`, a Java one returns `void`).
_CALL_NOISE = {
    "js": {"void", "require"},
    "go": {"make", "len", "cap", "append", "new", "panic", "recover", "copy"},
    "java": set(),
    "ruby": {"puts", "print", "require", "require_relative", "raise", "lambda", "proc"},
    "php": {"echo", "isset", "empty", "array", "list", "include", "require",
            "require_once", "include_once", "print", "unset"},
}

_JS_IDENT = r"[A-Za-z_$][\w$]*"
_JAVA_MODIFIERS = (r"(?:(?:public|private|protected|internal|static|final|abstract|"
                   r"synchronized|native|virtual|override|async|sealed|partial|extern|"
                   r"unsafe|new|default)\s+)*")

_FAMILIES = {
    "js": {
        "extensions": (".js", ".ts", ".jsx", ".tsx", ".mjs", ".cjs"),
        "defs": [
            re.compile(rf"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*({_JS_IDENT})\s*[<(]"),
            re.compile(rf"^\s*(?:export\s+)?(?:const|let|var)\s+({_JS_IDENT})\s*(?::[^=]+)?=\s*(?:async\s+)?"
                       rf"(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|{_JS_IDENT}\s*=>)"),
            # obj.prop = function name(...) / exports.prop = async (...) => - the
            # property name is what callers use (res.send(...), utils.foo(...)).
            re.compile(rf"^\s*(?:{_JS_IDENT}\.)+({_JS_IDENT})\s*=\s*(?:async\s+)?"
                       rf"(?:function\b|\([^)]*\)\s*=>|{_JS_IDENT}\s*=>)"),
            # Object-literal members: name: function(...) / name: (...) =>
            re.compile(rf"^\s*({_JS_IDENT})\s*:\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>)"),
            re.compile(rf"^\s*(?:(?:public|private|protected|static|async|readonly|override|get|set)\s+)*"
                       rf"\*?\s*({_JS_IDENT})\s*\([^()]*\)\s*(?::\s*[^{{=()]+)?\{{\s*$"),
        ],
        "calls": [re.compile(rf"({_JS_IDENT})\s*(?:<[^<>()]*>)?\s*\(")],
        "comments": ("//", "/*", "*"),
    },
    "go": {
        "extensions": (".go",),
        "defs": [re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*[\[(]")],
        "calls": [re.compile(r"([A-Za-z_]\w*)\s*\(")],
        "comments": ("//", "/*", "*"),
    },
    "java": {
        "extensions": (".java", ".cs"),
        "defs": [re.compile(rf"^\s*{_JAVA_MODIFIERS}(?:<[^>]+>\s+)?([\w<>\[\],.?]+)\s+([A-Za-z_]\w*)\s*\([^;]*$")],
        "calls": [re.compile(r"([A-Za-z_]\w*)\s*(?:<[^<>()]*>)?\s*\(")],
        "comments": ("//", "/*", "*"),
    },
    "ruby": {
        "extensions": (".rb",),
        "defs": [re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[?!]?)")],
        "calls": [re.compile(r"([A-Za-z_]\w*[?!]?)\s*\("), re.compile(r"\.([A-Za-z_]\w*[?!]?)")],
        "comments": ("#",),
    },
    "php": {
        "extensions": (".php",),
        "defs": [re.compile(r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*"
                            r"function\s+&?\s*([A-Za-z_]\w*)\s*\(")],
        "calls": [re.compile(r"([A-Za-z_]\w*)\s*\(")],
        "comments": ("//", "#", "/*", "*"),
    },
}

_EXT_TO_FAMILY = {ext: fam for fam, spec in _FAMILIES.items() for ext in spec["extensions"]}


def family_of(path: str):
    return _EXT_TO_FAMILY.get(os.path.splitext(path)[1].lower())


def _def_name(family: str, match):
    if family == "java":
        type_token, name = match.group(1), match.group(2)
        if type_token in _CONTROL or name in _CONTROL:
            return None
        return name
    name = match.group(1)
    return None if name in _CONTROL else name


def _is_comment(stripped: str, markers) -> bool:
    """A bare `*` marker only counts as a comment in the block-comment style
    (`* text`, `*/`, a lone `*`), so JS/TS generator methods (`*items() {`)
    and lines continuing a multiplication are still scanned."""
    for marker in markers:
        if not stripped.startswith(marker):
            continue
        if marker != "*":
            return True
        rest = stripped[1:]
        if not rest or rest[0] in " \t/":
            return True
    return False


def scan_source(family: str, text: str):
    """Returns (defs, calls): defs = [(lineno, name)] sorted by line;
    calls = [(lineno, name)]. Pure function - the unit under test."""
    spec = _FAMILIES[family]
    skip_calls = _CONTROL | _CALL_NOISE[family]
    defs, calls = [], []
    for lineno, line in enumerate(text.splitlines(), start=1):
        stripped = line.lstrip()
        if not stripped or _is_comment(stripped, spec["comments"]):
            continue
        def_name = None
        for pattern in spec["defs"]:
            m = pattern.match(line)
            if m:
                def_name = _def_name(family, m)
                if def_name:
                    defs.append((lineno, def_name))
                    break
        for pattern in spec["calls"]:
            for m in pattern.finditer(line):
                name = m.group(1)
                if name in skip_calls or name == def_name:
                    continue
                calls.append((lineno, name))
    return defs, calls


def _iter_source_files(repo_root):
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            full = os.path.join(dirpath, name)
            if family_of(name) and not os.path.islink(full):
                yield full


def build_index(repo_root: str) -> dict:
    """{"defs": {relpath: [(lineno, name)]},
        "calls": {family: {name: [(relpath, lineno)]}}}"""
    defs_by_file = {}
    calls = {}
    for full in _iter_source_files(repo_root):
        try:
            if os.path.getsize(full) > MAX_FILE_BYTES:
                continue
            with open(full, "r", encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError):
            continue
        rel = os.path.relpath(full, repo_root).replace(os.sep, "/")
        family = family_of(rel)
        file_defs, file_calls = scan_source(family, text)
        defs_by_file[rel] = file_defs
        family_calls = calls.setdefault(family, {})
        for lineno, name in file_calls:
            family_calls.setdefault(name, []).append((rel, lineno))
    return {"defs": defs_by_file, "calls": calls}


def _enclosing(index: dict, relpath: str, lineno: int):
    defs = index["defs"].get(relpath, [])
    pos = bisect.bisect_right([d[0] for d in defs], lineno) - 1
    return defs[pos][1] if pos >= 0 else None


def changed_definitions(index: dict, relpath: str, line_ranges: list) -> list:
    """Names defined in relpath whose def line is inside one of line_ranges
    ([(start, end_exclusive)]); every def in the file when ranges is empty."""
    return [
        name for lineno, name in index["defs"].get(relpath, [])
        if not line_ranges or any(start <= lineno < end for start, end in line_ranges)
    ]


def callers_of(index: dict, relpath: str, name: str) -> list:
    """Sorted, de-duplicated "path:function" labels (or "path:line" for a
    call outside any known function) for calls to `name` in relpath's
    language family."""
    family = family_of(relpath)
    labels = set()
    for call_path, lineno in index["calls"].get(family, {}).get(name, []):
        enclosing = _enclosing(index, call_path, lineno)
        if call_path == relpath and enclosing == name:
            continue  # recursion / the definition's own body
        labels.add(f"{call_path}:{enclosing}" if enclosing else f"{call_path}:{lineno}")
    return sorted(labels)
