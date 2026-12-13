"""Tests for language-aware comment/whitespace stripping, path classification, and temp script detection."""

from pathlib import Path

from claudit.code_metrics import (
    analyze_bash_command,
    analyze_code_text,
    classify_path,
    diff_added_text,
)
from claudit.config import ClauditConfig, RepoConfig


def test_python_comment_and_docstring_stripping() -> None:
    src = '''
"""Module docstring
spanning two lines
"""
# A comment
import os

def greet(name: str) -> str:
    """Function docstring."""
    msg = "hello # not a comment"  # trailing comment
    return msg + name
'''
    stats = analyze_code_text(src, "src/app.py")
    assert stats.code_lines == 4
    assert 'msg = "hello # not a comment"' in stats.normalized_code_lines


def test_cpp_and_ocaml_and_lisp_nested_comments() -> None:
    cpp = """
// header comment
/* multi-line
   comment */
int add(int a, int b) { // inline
    const char* s = "// keep me";
    return a + b;
}
"""
    assert analyze_code_text(cpp, "src/math.cpp").code_lines == 4

    ocaml = """
(* outer (* nested comment *) still comment *)
let id (x : 'a) : 'a = x
"""
    assert analyze_code_text(ocaml, "src/id.ml").code_lines == 1

    nine_score = """
; line comment
#| outer
   #| nested |#
   still comment |#
(define (f x) '(a b)) ; trailing
"""
    assert analyze_code_text(nine_score, "bootstrap/elaborate.9score").code_lines == 1


def test_diff_added_text_counts_only_changes() -> None:
    old = "a = 1\nb = 2\nc = 3\nd = 4\n"
    new = "a = 1\nb = 20\nc = 3\nd = 4\ne = 5\n"
    added = diff_added_text(old, new)
    assert added.splitlines() == ["b = 20", "e = 5"]


def test_classify_path_categories() -> None:
    cfg = ClauditConfig()
    root = Path("/repo")
    assert classify_path("/repo/src/compiler.cpp", cfg, repo_root=root) == "prod"
    assert classify_path("/repo/bootstrap/elaborate.9score", cfg, repo_root=root) == "prod"
    assert classify_path("/repo/tests/unit/test_compiler.cpp", cfg, repo_root=root) == "test"
    assert classify_path("/repo/tests/behavioral/probes/514_run.9score", cfg, repo_root=root) == "test"
    assert classify_path("/repo/README.md", cfg, repo_root=root) == "doc"
    assert classify_path("/repo/pyproject.toml", cfg, repo_root=root) == "config"
    assert classify_path("/tmp/quick_check.py", cfg, repo_root=root) == "temp"
    assert classify_path("/home/u/.claude/projects/-repo/memory/notes.md", cfg, repo_root=root) == "memory"

    # Repo-specific test pattern override
    rc = RepoConfig(test_patterns=[r"^qa/"])
    assert classify_path("/repo/qa/check.py", cfg, repo_cfg=rc, repo_root=root) == "test"


def test_analyze_bash_command_temp_scripts_and_rm() -> None:
    heredoc = """python3 - <<'EOF'
# throwaway debug script
import sys
print("hi")
print("bye")
EOF
rm -f /tmp/scratch.py scratch_local.py
"""
    res = analyze_bash_command(heredoc)
    assert res.is_temp_script is True
    assert res.temp_lines == 3
    assert "/tmp/scratch.py" in res.removed_paths
    assert "scratch_local.py" in res.removed_paths

    inline = 'python3 -c "import os; print(os.getcwd())"'
    res2 = analyze_bash_command(inline)
    assert res2.is_temp_script is True
    assert res2.temp_lines == 1
