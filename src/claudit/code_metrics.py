"""Language-aware code line counter, comment/whitespace stripper, and throwaway script detector."""

from __future__ import annotations

from dataclasses import dataclass
import difflib
import hashlib
from pathlib import Path
import re
from typing import Literal

from claudit.config import ClauditConfig, LanguageOverride, RepoConfig

FileCategory = Literal["prod", "test", "doc", "config", "temp", "memory", "other"]


@dataclass(frozen=True)
class LanguageSpec:
    name: str
    line_comment: str | None = None
    block_start: str | None = None
    block_end: str | None = None
    nested_block: bool = False
    single_quote_string: bool = True
    triple_quote_docstring: bool = False


C_STYLE = LanguageSpec("c-style", line_comment="//", block_start="/*", block_end="*/")
C_RUST = LanguageSpec(
    "rust",
    line_comment="//",
    block_start="/*",
    block_end="*/",
    nested_block=True,
    single_quote_string=False,  # lifetimes like 'a
)
HASH_STYLE = LanguageSpec("hash", line_comment="#")
PYTHON_STYLE = LanguageSpec("python", line_comment="#", triple_quote_docstring=True)
OCAML_STYLE = LanguageSpec(
    "ocaml",
    line_comment=None,
    block_start="(*",
    block_end="*)",
    nested_block=True,
    single_quote_string=False,  # type vars 'a
)
LISP_STYLE = LanguageSpec(
    "lisp",
    line_comment=";",
    block_start="#|",
    block_end="|#",
    nested_block=True,
    single_quote_string=False,  # quote syntax 'x
)
HASKELL_STYLE = LanguageSpec(
    "haskell",
    line_comment="--",
    block_start="{-",
    block_end="-}",
    nested_block=True,
    single_quote_string=False,
)
SQL_STYLE = LanguageSpec("sql", line_comment="--", block_start="/*", block_end="*/")
LUA_STYLE = LanguageSpec("lua", line_comment="--", block_start="--[[", block_end="]]")
HTML_STYLE = LanguageSpec("html", line_comment=None, block_start="<!--", block_end="-->")
CSS_STYLE = LanguageSpec("css", line_comment="//", block_start="/*", block_end="*/")
PERCENT_STYLE = LanguageSpec("percent", line_comment="%")
JULIA_STYLE = LanguageSpec("julia", line_comment="#", block_start="#=", block_end="=#", nested_block=True)
ASM_STYLE = LanguageSpec("asm", line_comment=";", block_start="/*", block_end="*/", single_quote_string=False)

EXTENSION_LANGUAGES: dict[str, LanguageSpec] = {
    # C / C++ / C-family
    ".c": C_STYLE,
    ".h": C_STYLE,
    ".cc": C_STYLE,
    ".cpp": C_STYLE,
    ".cxx": C_STYLE,
    ".hh": C_STYLE,
    ".hpp": C_STYLE,
    ".hxx": C_STYLE,
    ".ipp": C_STYLE,
    ".tpp": C_STYLE,
    ".cu": C_STYLE,
    ".cuh": C_STYLE,
    ".m": C_STYLE,
    ".mm": C_STYLE,
    ".cs": C_STYLE,
    ".java": C_STYLE,
    ".js": C_STYLE,
    ".jsx": C_STYLE,
    ".mjs": C_STYLE,
    ".cjs": C_STYLE,
    ".ts": C_STYLE,
    ".tsx": C_STYLE,
    ".go": C_STYLE,
    ".swift": C_STYLE,
    ".kt": C_STYLE,
    ".kts": C_STYLE,
    ".scala": C_STYLE,
    ".zig": C_STYLE,
    ".d": C_STYLE,
    ".proto": C_STYLE,
    ".glsl": C_STYLE,
    ".wgsl": C_STYLE,
    ".v": C_STYLE,
    ".sv": C_STYLE,
    ".rs": C_RUST,
    # Python & Hash-comment languages
    ".py": PYTHON_STYLE,
    ".pyi": PYTHON_STYLE,
    ".pyx": PYTHON_STYLE,
    ".sh": HASH_STYLE,
    ".bash": HASH_STYLE,
    ".zsh": HASH_STYLE,
    ".fish": HASH_STYLE,
    ".rb": HASH_STYLE,
    ".pl": HASH_STYLE,
    ".pm": HASH_STYLE,
    ".r": HASH_STYLE,
    ".cmake": HASH_STYLE,
    ".mk": HASH_STYLE,
    ".nix": HASH_STYLE,
    ".awk": HASH_STYLE,
    ".sed": HASH_STYLE,
    ".tf": HASH_STYLE,
    ".hcl": HASH_STYLE,
    ".dockerfile": HASH_STYLE,
    ".ps1": HASH_STYLE,
    ".jl": JULIA_STYLE,
    # OCaml / ML
    ".ml": OCAML_STYLE,
    ".mli": OCAML_STYLE,
    ".mll": OCAML_STYLE,
    ".mly": OCAML_STYLE,
    ".sml": OCAML_STYLE,
    ".sig": OCAML_STYLE,
    ".fun": OCAML_STYLE,
    # Lisp / Scheme / Racket / 9s
    ".rkt": LISP_STYLE,
    ".scm": LISP_STYLE,
    ".ss": LISP_STYLE,
    ".lisp": LISP_STYLE,
    ".lsp": LISP_STYLE,
    ".cl": LISP_STYLE,
    ".el": LISP_STYLE,
    ".clj": LISP_STYLE,
    ".cljs": LISP_STYLE,
    ".cljc": LISP_STYLE,
    ".9score": LISP_STYLE,
    ".9s": LISP_STYLE,
    ".sexp": LISP_STYLE,
    # Haskell / SQL / Lua
    ".hs": HASKELL_STYLE,
    ".lhs": HASKELL_STYLE,
    ".elm": HASKELL_STYLE,
    ".sql": SQL_STYLE,
    ".lua": LUA_STYLE,
    ".ada": HASKELL_STYLE,
    ".adb": HASKELL_STYLE,
    ".ads": HASKELL_STYLE,
    # Web & Markup
    ".html": HTML_STYLE,
    ".htm": HTML_STYLE,
    ".xml": HTML_STYLE,
    ".xhtml": HTML_STYLE,
    ".vue": HTML_STYLE,
    ".svelte": HTML_STYLE,
    ".css": CSS_STYLE,
    ".scss": CSS_STYLE,
    ".sass": CSS_STYLE,
    ".less": CSS_STYLE,
    # Erlang / Prolog / Assembly
    ".erl": PERCENT_STYLE,
    ".hrl": PERCENT_STYLE,
    ".pro": PERCENT_STYLE,
    ".s": ASM_STYLE,
    ".asm": ASM_STYLE,
    ".ll": LISP_STYLE,  # LLVM IR uses ; comments
}

FILENAME_LANGUAGES: dict[str, LanguageSpec] = {
    "cmakelists.txt": HASH_STYLE,
    "makefile": HASH_STYLE,
    "gnumakefile": HASH_STYLE,
    "dockerfile": HASH_STYLE,
    "justfile": HASH_STYLE,
    "vagrantfile": HASH_STYLE,
    "gemfile": HASH_STYLE,
    "rakefile": HASH_STYLE,
    "dune": LISP_STYLE,
    "dune-project": LISP_STYLE,
}


@dataclass(frozen=True)
class CodeLineStats:
    total_lines: int
    code_lines: int
    comment_or_blank_lines: int
    normalized_code_lines: list[str]


def resolve_language(
    path: str | Path,
    cfg: ClauditConfig | None = None,
    repo_cfg: RepoConfig | None = None,
) -> LanguageSpec | None:
    p = Path(path)
    ext = p.suffix.lower()
    name = p.name.lower()

    override: LanguageOverride | None = None
    if repo_cfg and ext in repo_cfg.language_overrides:
        override = repo_cfg.language_overrides[ext]
    elif cfg and ext in cfg.custom_languages:
        override = cfg.custom_languages[ext]

    if override is not None:
        return LanguageSpec(
            name=f"custom:{ext}",
            line_comment=override.line_comment,
            block_start=override.block_start,
            block_end=override.block_end,
            nested_block=override.nested_block,
            single_quote_string=override.single_quote_string,
            triple_quote_docstring=override.triple_quote_docstring,
        )

    if name in FILENAME_LANGUAGES:
        return FILENAME_LANGUAGES[name]
    return EXTENSION_LANGUAGES.get(ext)


def classify_path(
    path: str | Path,
    cfg: ClauditConfig | None = None,
    repo_cfg: RepoConfig | None = None,
    repo_root: Path | None = None,
) -> FileCategory:
    """Classify a file path as prod, test, doc, config, temp, memory, or other."""
    cfg = cfg or ClauditConfig()
    raw_str = str(path).replace("\\", "/")

    # Claude memory / internal metadata files
    if "/.claude/" in raw_str or raw_str.startswith(".claude/"):
        if "/memory/" in raw_str or raw_str.endswith("CLAUDE.md"):
            return "memory"
        if "/worktrees/" not in raw_str:
            return "temp"

    # Compute repo-relative path for cleaner test/prod/temp matching
    rel = raw_str
    in_repo = False
    if repo_root is not None:
        try:
            rel = str(Path(path).resolve().relative_to(repo_root.resolve())).replace("\\", "/")
            in_repo = True
        except Exception:
            rel = raw_str
    # Strip `.claude/worktrees/<name>/` prefix if present
    rel = re.sub(r"^(?:.*/)?\.claude/worktrees/[^/]+/", "", rel)

    temp_check_target = rel if in_repo else raw_str
    for pat in cfg.temp_path_patterns:
        if re.search(pat, temp_check_target, re.IGNORECASE):
            return "temp"

    p = Path(rel)
    ext = p.suffix.lower()
    name_lower = p.name.lower()

    if repo_cfg:
        for pat in repo_cfg.ignore_patterns:
            if re.search(pat, rel, re.IGNORECASE):
                return "other"

    is_known_code = resolve_language(p, cfg, repo_cfg) is not None or (
        repo_cfg is not None and ext in repo_cfg.extra_code_extensions
    )

    if not is_known_code:
        if ext in cfg.doc_extensions or name_lower in {"readme", "license", "changelog", "authors", "todo"}:
            return "doc"
        if ext in cfg.config_extensions or name_lower.startswith("."):
            return "config"
        return "other"

    test_patterns = list(cfg.test_patterns)
    if repo_cfg:
        test_patterns.extend(repo_cfg.test_patterns)
    for pat in test_patterns:
        if re.search(pat, rel, re.IGNORECASE):
            return "test"

    return "prod"


def strip_comments_and_extract_code_lines(
    text: str,
    spec: LanguageSpec | None,
) -> CodeLineStats:
    """Strip comments and whitespace line-by-line, returning real code line counts and normalized lines.

    Handles line comments, single/nested block comments, string literals with escapes,
    and Python standalone triple-quoted docstrings.
    """
    lines = text.splitlines()
    if not lines:
        return CodeLineStats(0, 0, 0, [])

    if spec is None:
        # Unknown/plain text: count non-blank lines
        code = [ln.strip() for ln in lines if ln.strip()]
        return CodeLineStats(len(lines), len(code), len(lines) - len(code), code)

    line_c = spec.line_comment
    blk_s = spec.block_start
    blk_e = spec.block_end
    nested = spec.nested_block
    sq_str = spec.single_quote_string
    py_doc = spec.triple_quote_docstring

    block_depth = 0
    in_triple: str | None = None
    triple_is_docstring = False
    code_lines: list[str] = []

    for raw_line in lines:
        i = 0
        n = len(raw_line)
        in_str: str | None = None
        buf: list[str] = []

        while i < n:
            # Inside Python triple-quoted string / docstring
            if in_triple is not None:
                if raw_line.startswith(in_triple, i):
                    if not triple_is_docstring:
                        buf.append(in_triple)
                    i += 3
                    in_triple = None
                    triple_is_docstring = False
                else:
                    if not triple_is_docstring:
                        buf.append(raw_line[i])
                    i += 1
                continue

            # Inside block comment
            if block_depth > 0:
                if nested and blk_s and raw_line.startswith(blk_s, i):
                    block_depth += 1
                    i += len(blk_s)
                elif blk_e and raw_line.startswith(blk_e, i):
                    block_depth -= 1
                    i += len(blk_e)
                else:
                    i += 1
                continue

            # Inside regular single-line string literal
            if in_str is not None:
                ch = raw_line[i]
                buf.append(ch)
                if ch == "\\" and i + 1 < n:
                    buf.append(raw_line[i + 1])
                    i += 2
                    continue
                if ch == in_str:
                    in_str = None
                i += 1
                continue

            # Python triple quotes
            if py_doc and (raw_line.startswith('"""', i) or raw_line.startswith("'''", i)):
                delim = raw_line[i : i + 3]
                # Treat as docstring comment if nothing precedes it on this line (or only string prefix r/u/f)
                before = "".join(buf).strip()
                is_doc = before == "" or before.lower() in {"r", "u", "b", "f", "rf", "fr"}
                if is_doc:
                    buf.clear()
                    in_triple = delim
                    triple_is_docstring = True
                else:
                    buf.append(delim)
                    in_triple = delim
                    triple_is_docstring = False
                i += 3
                continue

            # Start of block comment (check BEFORE line comment for Lua `--[[` vs `--`)
            if blk_s and raw_line.startswith(blk_s, i):
                block_depth = 1
                i += len(blk_s)
                continue

            # Start of line comment
            if line_c and raw_line.startswith(line_c, i):
                break

            # Start of string literal
            ch = raw_line[i]
            if ch == '"' or (sq_str and ch == "'"):
                in_str = ch
                buf.append(ch)
                i += 1
                continue

            buf.append(ch)
            i += 1

        cleaned = " ".join("".join(buf).split())
        if cleaned:
            code_lines.append(cleaned)

    return CodeLineStats(
        total_lines=len(lines),
        code_lines=len(code_lines),
        comment_or_blank_lines=len(lines) - len(code_lines),
        normalized_code_lines=code_lines,
    )


def analyze_code_text(
    text: str,
    path: str | Path,
    cfg: ClauditConfig | None = None,
    repo_cfg: RepoConfig | None = None,
) -> CodeLineStats:
    spec = resolve_language(path, cfg, repo_cfg)
    return strip_comments_and_extract_code_lines(text, spec)


def diff_added_text(old_string: str, new_string: str) -> str:
    """Return only the newly added or modified lines from an Edit tool replacement."""
    old_lines = old_string.splitlines()
    new_lines = new_string.splitlines()
    sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    added: list[str] = []
    for tag, _i1, _i2, j1, j2 in sm.get_opcodes():
        if tag in ("insert", "replace"):
            added.extend(new_lines[j1:j2])
    return "\n".join(added)


def hash_code_line(normalized_line: str) -> str:
    """Short stable hash for line-level survival tracking."""
    return hashlib.sha1(normalized_line.encode("utf-8", errors="replace")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Temporary / throwaway Bash script detection
# ---------------------------------------------------------------------------

_HEREDOC_RE = re.compile(
    r"(?P<cmd>[^\n]*?)\s*<<-?\s*['\"]?(?P<delim>[A-Za-z_][A-Za-z0-9_]*)['\"]?(?P<after>[^\n]*)\n(?P<body>.*?)\n(?P=delim)(?:\s|$)",
    re.DOTALL,
)

_INLINE_SCRIPT_RE = re.compile(
    r"\b(?P<interp>python3?|node|ruby|perl|bash|sh|awk|racket)\b[^\n]*?\s-(?:c|e)\s+(?P<quote>['\"])(?P<body>.+?)(?P=quote)",
    re.DOTALL,
)

_RM_CMD_RE = re.compile(r"(?:^|[;&|]\s*)rm\s+(?:-[rfivd]+\s+)*(.+?)(?:$|[;&|])", re.MULTILINE)


@dataclass(frozen=True)
class TempBashAnalysis:
    is_temp_script: bool
    reason: str | None
    temp_lines: int
    total_script_lines: int
    removed_paths: list[str]


def _interp_to_spec(cmd_hint: str) -> LanguageSpec:
    low = cmd_hint.lower()
    if "python" in low:
        return PYTHON_STYLE
    if "node" in low or "js" in low:
        return C_STYLE
    if "racket" in low or "9s" in low:
        return LISP_STYLE
    return HASH_STYLE


def analyze_bash_command(command: str) -> TempBashAnalysis:
    """Detect inline throwaway scripts, heredocs, and temp file creation/removal in Bash tool calls."""
    if not command or not command.strip():
        return TempBashAnalysis(False, None, 0, 0, [])

    removed_paths: list[str] = []
    if "rm " in command or "rm\t" in command:
        for m in _RM_CMD_RE.finditer(command):
            tokens = m.group(1).strip().split()
            for tok in tokens:
                cleaned = tok.strip("'\"")
                if cleaned and not cleaned.startswith("-"):
                    removed_paths.append(cleaned)

    temp_lines = 0
    total_lines = 0
    reasons: list[str] = []

    # 1. Heredocs (e.g. `python3 - <<'EOF'`, `cat <<EOF > /tmp/foo.py`, etc.)
    if "<<" in command:
        for m in _HEREDOC_RE.finditer(command):
            cmd_line = f"{m.group('cmd')} {m.group('after')}"
            body = m.group("body")
            is_tmp_redir = bool(re.search(r">\s*['\"]?(/tmp/|/var/tmp/|/dev/shm/)", cmd_line))
            is_interp = bool(re.search(r"\b(python3?|bash|sh|node|ruby|perl|racket|ocaml)\b", cmd_line))
            if is_tmp_redir or is_interp:
                spec = _interp_to_spec(cmd_line)
                stats = strip_comments_and_extract_code_lines(body, spec)
                if stats.code_lines > 0:
                    temp_lines += stats.code_lines
                    total_lines += stats.total_lines
                    reasons.append("bash_heredoc_tmp" if is_tmp_redir else "bash_heredoc_script")

    # 2. Inline interpreter one-liners (`python3 -c '...'`, `node -e '...'`, etc.)
    if temp_lines == 0 and (" -c " in command or " -e " in command):
        for m in _INLINE_SCRIPT_RE.finditer(command):
            interp = m.group("interp")
            body = m.group("body")
            # Ignore trivial 1-word shell invocations
            if len(body.strip()) < 12:
                continue
            spec = _interp_to_spec(interp)
            stats = strip_comments_and_extract_code_lines(body, spec)
            if stats.code_lines > 0:
                temp_lines += stats.code_lines
                total_lines += stats.total_lines
                reasons.append(f"bash_inline_{interp}")

    return TempBashAnalysis(
        is_temp_script=temp_lines > 0,
        reason=",".join(dict.fromkeys(reasons)) if reasons else None,
        temp_lines=temp_lines,
        total_script_lines=total_lines,
        removed_paths=removed_paths,
    )
