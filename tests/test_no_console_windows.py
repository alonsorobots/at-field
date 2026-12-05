"""Nothing AT-Field starts may open a console window on the user's desktop.

THE BUG (Chronos, 2026-12-04 15:01:05, caught by a window watcher): the tray
(`at-field-tray.exe`, a GUI-subsystem process with NO console) ran
`sc.exe query ATFieldWatchdog` through a bare `std::process::Command`.
sc.exe is a console program, so Windows gave it a brand-new console -- on
Windows 11 a Windows Terminal window that flashed on the desktop for ~0.5 s.
It fires whenever one /health poll fails (the setup screen mounts and probes
the service), so it recurs at random, mid-typing.

The rule: a console-less parent must start every child with
CREATE_NO_WINDOW (0x08000000).

  * Tray (Rust): every process goes through `hidden_command()` in
    service_installer.rs, which sets the flag. Any `Command::new` anywhere
    else in the crate fails here, as does the shell plugin (it can spawn
    sidecars from the webview, out of this test's sight).
  * Service (Python): every subprocess call passes `creationflags=`, except
    the few listed in ALLOWED with the reason they cannot flash.

This is a static check on purpose: a window only appears on an interactive
desktop, so no unit test can observe it. The behavioural check is the
watcher (EnumWindows for ConsoleWindowClass / CASCADIA_HOSTING_WINDOW_CLASS)
run while the code path fires; see CHANGELOG (tray 0.4.12).
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TRAY_CRATE = REPO / "at-field-tray" / "src-tauri"
TRAY_SRC = TRAY_CRATE / "src"
PY_SRC = REPO / "src" / "atfield"

# (path relative to src/atfield, enclosing function) -> why it cannot flash.
ALLOWED = {
    ("cli.py", "install"): "interactive `atf install`, run from a terminal; the user must SEE the "
    "installer's output, and a console parent's child shares that console (no new window)",
    ("cli.py", "uninstall"): "interactive `atf uninstall`; same as install",
    ("collectors/amd.py", "_run_rocm_smi_json"): "runs inside the service (session 0, no desktop) "
    "or `atf doctor` from a terminal; no console-less parent constructs the AMD collector",
}

SPAWNERS = {"run", "Popen", "call", "check_call", "check_output"}


def _strip_rust_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(line.split("//", 1)[0] for line in text.splitlines())


def _fn_body(text: str, name: str) -> tuple[int, int]:
    """(start, end) offsets of `fn name`'s brace-delimited body."""
    m = re.search(r"\bfn\s+" + re.escape(name) + r"\s*\(", text)
    assert m, f"fn {name} not found"
    i = text.index("{", m.end())
    depth = 0
    for j in range(i, len(text)):
        if text[j] == "{":
            depth += 1
        elif text[j] == "}":
            depth -= 1
            if depth == 0:
                return m.start(), j + 1
    raise AssertionError(f"unbalanced braces in fn {name}")


def _rust_files() -> list[Path]:
    files = sorted(TRAY_SRC.rglob("*.rs"))
    build = TRAY_CRATE / "build.rs"
    if build.exists():
        files.append(build)
    return files


def test_scanner_sees_the_tray_crate():
    """Fail loudly on a rename/move instead of scanning nothing and passing."""
    names = {p.name for p in _rust_files()}
    assert "service_installer.rs" in names and "lib.rs" in names, names


def test_tray_spawns_only_through_hidden_command():
    offenders = []
    for path in _rust_files():
        code = _strip_rust_comments(path.read_text(encoding="utf-8"))
        allowed = (
            _fn_body(code, "hidden_command")
            if path.name == "service_installer.rs" and re.search(r"\bfn\s+hidden_command\b", code)
            else None
        )
        for m in re.finditer(r"Command\s*::\s*new\s*\(", code):
            if allowed and allowed[0] <= m.start() < allowed[1]:
                continue
            line = code.count("\n", 0, m.start()) + 1
            offenders.append(f"{path.relative_to(REPO)}:{line}")
        for m in re.finditer(r"\b(CreateProcess\w*|ShellExecute\w*|WinExec)\b", code):
            line = code.count("\n", 0, m.start()) + 1
            offenders.append(f"{path.relative_to(REPO)}:{line} ({m.group(1)})")
    assert not offenders, (
        "the tray has no console: start processes via hidden_command() (CREATE_NO_WINDOW), "
        f"or a console window flashes on the desktop. Bare spawns at: {offenders}"
    )


def test_hidden_command_really_sets_create_no_window():
    code = _strip_rust_comments((TRAY_SRC / "service_installer.rs").read_text(encoding="utf-8"))
    s, e = _fn_body(code, "hidden_command")
    body = code[s:e]
    assert re.search(r"\.creation_flags\(\s*CREATE_NO_WINDOW\s*\)", body), body
    m = re.search(r"const\s+CREATE_NO_WINDOW\s*:\s*u32\s*=\s*(0x[0-9A-Fa-f_]+)", code)
    assert m and int(m.group(1).replace("_", ""), 16) == 0x08000000
    # and it is actually used (the two real spawns go through it)
    assert len(re.findall(r"\bhidden_command\s*\(", code)) >= 3  # definition + 2 call sites


def test_tray_has_no_shell_plugin():
    cargo = (TRAY_CRATE / "Cargo.toml").read_text(encoding="utf-8")
    assert "tauri-plugin-shell" not in cargo, "shell plugin spawns processes outside hidden_command()"


def _enclosing_function(tree: ast.AST, target: ast.AST) -> str:
    best = "<module>"
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.lineno <= target.lineno <= (node.end_lineno or node.lineno):
                best = node.name  # innermost wins: ast.walk is breadth-first
    return best


def test_python_spawns_pass_creationflags():
    seen = 0
    offenders = []
    for path in sorted(PY_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(PY_SRC).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            f = node.func
            mod = f.value.id if isinstance(f.value, ast.Name) else None
            is_spawn = (mod == "subprocess" and f.attr in SPAWNERS) or (
                mod == "os" and f.attr in {"system", "popen", "startfile"}
            )
            if not is_spawn:
                continue
            seen += 1
            if any(k.arg == "creationflags" for k in node.keywords):
                continue
            if (rel, _enclosing_function(tree, node)) in ALLOWED:
                continue
            offenders.append(f"src/atfield/{rel}:{node.lineno} ({_enclosing_function(tree, node)})")
    assert seen >= 5, f"scanner found only {seen} spawn sites -- did src/atfield move?"
    assert not offenders, (
        "pass creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0), or add the site to "
        f"ALLOWED with the reason it cannot open a window: {offenders}"
    )
