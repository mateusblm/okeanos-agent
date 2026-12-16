"""The Okeanos rules. Input: a normalized Event. Output: a Decision.

Nothing here knows which agent is calling. Per-repo commands live in
docs/agents/checks.json (written by the okeanos-onboard skill); state lives under
<git-common-dir>/okeanos/, never in the working tree.
"""

import fnmatch
import hashlib
import json
import os
import re
import shlex
import tempfile
import time

from . import approvals
from .model import (ALLOW, ASK, BLOCK, DENY, EDIT, MULTI_EDIT, POST_TOOL, PRE_TOOL, PROMPT,
                    SESSION_START, SHELL, STOP, WRITE, Decision)
from .packages import check_package, package_requests
from .plumbing import committed, fallback_dir, git, load_checks, load_state, run, save_state, state_path, tail

MAX_BLOCKS = 3
# A check command that the shell can't find: sh, dash, bash, and cmd.exe in English and Portuguese
# (cmd.exe exits 1 and writes in the console code page, so only the unaccented words are matched).
COMMAND_MISSING = re.compile(r"command not found|^\S*sh: \d+: .*: not found$|is not recognized as an internal or "
                             r"external command|reconhecido como um comando interno"
                             r"|^.*python[\w.]*(?:\.exe)?: No module named \S+\s*$", re.I | re.M)
# What tells one failure from another: lines naming a failure, without durations, paths and long numbers
# (timestamps, ids, ports), which change on every run. Small numbers stay: "38/39 passed" is a different failure.
FAILURE_LINE = re.compile(r"\b(fail|failed|failure|error|errors|exception|assert)\b", re.I)
FAILURE_NOISE = [(re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:ms|s|sec|seconds)\b"), "<t>"),
                 (re.compile(r"\S*[A-Za-z]\S*[\\/]\S*|\S*[\\/]\S*[A-Za-z]\S*"), "<path>"),  # not "38/39"
                 (re.compile(r"\b[0-9a-f]{7,}\b", re.I), "<id>"),
                 (re.compile(r"\d{4,}"), "<n>")]
HANDOFF_MARK = "[Okeanos] precisa de você"
# Still accepted from sessions and agents that started with the old process text.
HANDOFF_MARKS = (HANDOFF_MARK, "**Okeanos** · precisa de você")
DEFAULT_MAX_LINES = 400

TEST_PATTERNS = [
    r"(^|/)(test|tests|__tests__|spec|specs|Tests|androidTest|testFixtures)/",
    r"\.(test|spec)\.[A-Za-z]+$",  # foo.test.ts, foo.spec.js, foo.test.py...
    r"(^|/)test_[^/]+\.py$",
    r"_(test|spec)\.(py|go|rb|exs|lua|dart|cpp|cc|c)$",
    r"(Test|Tests|Spec|IT)\.(java|kt|kts|scala|cs|fs|swift|php|groovy)$",
]

DOC_PATTERNS = [r"\.(md|mdx|txt|rst)$", r"(^|/)docs/", r"(^|/)\.scratch/", r"(^|/)CHANGELOG"]
LOCKFILES = r"(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|poetry\.lock|uv\.lock|Cargo\.lock|go\.sum)$"

SKIP_MARKERS = re.compile(
    r"\.(skip|only)\(|\b(xit|xdescribe|xtest|fit|fdescribe)\(|@pytest\.mark\.(skip|xfail)|@unittest\.skip|"
    r"\bpytest\.skip\(|\bt\.Skip(Now|f)?\(|#\[ignore\]|@Disabled|@Ignore|\[Ignore\]|\[Fact\(Skip|"
    r"markTestSkipped|@tag\s+:skip|^pending\b|^skip\s*\(|@Skip"
)
ASSERTION = re.compile(
    r"\b(expect|assert\w*|should|verify|require\.\w+)\b|\.to(Be|Equal|Throw|Match|Have|Contain)|"
    r"\bt\.(Error|Fatal)|\bAssert\.\w+|\$this->assert|\bXCTAssert\w*|\bassert!|\bassert_eq!|\bshouldBe\b|\bexpectThat\b"
)

SECRET_PATTERNS = [
    ("AWS access key", r"AKIA[0-9A-Z]{16}"),
    ("GitHub token", r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,})"),
    ("Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    ("Private key", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    ("Stripe live key", r"\b[sr]k_live_[A-Za-z0-9]{20,}"),
    ("Google API key", r"\bAIza[0-9A-Za-z_-]{35}"),
    ("Anthropic API key", r"\bsk-ant-[A-Za-z0-9_-]{20,}"),
    ("OpenAI API key", r"\bsk-(proj-)?[A-Za-z0-9_-]{40,}"),
]

SUPPRESSION = re.compile(
    r"@ts-(ignore|nocheck|expect-error)|eslint-disable|biome-ignore|#\s*type:\s*ignore|#\s*noqa|pylint:\s*disable|"
    r"#\s*pyright:\s*ignore|\bas any\b|:\s*any\b|<any>|@SuppressWarnings|@Suppress\(|#\[allow\(|"
    r"//\s*nolint|#\s*nosec|rubocop:disable|@phpstan-ignore|@psalm-suppress|#pragma warning disable|"
    r"SuppressMessage|NOSONAR|swiftlint:disable|//\s*@ts-|#\s*noinspection"
)


def is_test(rel, checks):
    pats = TEST_PATTERNS + list(checks.get("testPatterns", []))
    return any(re.search(p, rel) for p in pats)


def is_doc(rel):
    return any(re.search(p, rel) for p in DOC_PATTERNS)


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def decide(event, ctx):
    """The one function dialects call (through the cli). Never raises on purpose,
    but the caller still treats any exception as allow."""
    if not ctx.root and event.kind != PRE_TOOL:
        return Decision()
    if event.kind == SESSION_START:
        return session_start(event, ctx)
    if event.kind == PROMPT:
        return prompt(event, ctx)
    if event.kind == PRE_TOOL:
        if event.tool == SHELL:
            decision, label = pre_shell(event, ctx), "pre-bash"
        elif event.tool in (EDIT, WRITE, MULTI_EDIT):
            decision, label = pre_edit(event, ctx), "pre-edit"
        else:
            return Decision()
        if decision.action in (ASK, DENY):
            ctx.log(f"{label}:{decision.action}", decision.reason.splitlines()[0] if decision.reason else "")
        return decision
    if event.kind == POST_TOOL:
        return post_edit(event, ctx)
    if event.kind == STOP:
        return stop(event, ctx)
    return Decision()


# ---------------------------------------------------------------------------
# session_start: record the session's starting HEAD
# ---------------------------------------------------------------------------

def session_start(event, ctx):
    path = state_path(ctx.root, event.session_id)
    if path:
        state = load_state(path)
        if "start_head" not in state:
            state["start_head"] = git(ctx.root, "rev-parse", "HEAD") or ""
            state["started_at"] = time.time()
            save_state(path, state)
    return Decision()


# ---------------------------------------------------------------------------
# pre_tool / shell: publish gate (G2), dangerous git/rm, secrets, packages, test writes
# ---------------------------------------------------------------------------

def split_segments(command):
    """Split on unquoted &&, ||, ;, | and newlines (separators inside quotes stay put)."""
    segments, buf, quote, i = [], [], None, 0
    while i < len(command):
        ch = command[i]
        if quote:
            if ch == "\\" and quote == '"' and i + 1 < len(command):
                buf.append(command[i:i + 2])
                i += 2
                continue
            if ch == quote:
                quote = None
            buf.append(ch)
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif command.startswith(("&&", "||"), i):
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        elif ch in ";|\n":
            segments.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [s.strip() for s in segments if s.strip()]


def tokens(segment):
    try:
        return shlex.split(segment)
    except ValueError:
        return segment.split()


def strip_env_prefix(toks):
    i = 0
    while i < len(toks) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[i]):
        i += 1
    if i < len(toks) and toks[i] in ("sudo", "command", "exec", "time"):
        i += 1
    return toks[i:]


def check_git(toks, root):
    """Return (action, reason) for a git invocation, or None."""
    if not toks or toks[0] != "git":
        return None
    args = toks[1:]
    while args and args[0] in ("-C", "-c"):
        args = args[2:]
    if not args:
        return None
    sub, rest = args[0], args[1:]
    if "--no-verify" in rest or (sub == "commit" and "-n" in rest):
        return (DENY, "[Okeanos] --no-verify pula os hooks de verificação do repositório. Corrija o que o hook acusa em vez de pulá-lo.")
    if sub == "push":
        if any(a in ("--force", "-f") or (a.startswith("-") and not a.startswith("--") and "f" in a) for a in rest):
            return (DENY, "[Okeanos] force push reescreve histórico publicado. Se for mesmo necessário, o usuário roda o comando.")
        return (ASK, "[Okeanos] G2: publicar (git push) exige a sua aprovação. Confira o resumo do G2 antes de aprovar.")
    if sub == "merge":
        branch = git(root, "rev-parse", "--abbrev-ref", "HEAD") if root else None
        if branch in ("main", "master", "develop", "trunk"):
            return (ASK, f"[Okeanos] G2: merge na branch padrão ({branch}) exige a sua aprovação.")
    return None


def check_cli_publish(toks):
    if len(toks) >= 3 and toks[0] in ("gh", "glab") and toks[1] in ("pr", "mr") and toks[2] in ("create", "merge"):
        return (ASK, f"[Okeanos] G2: `{' '.join(toks[:3])}` publica o trabalho e exige a sua aprovação.")
    return None


def check_rm(toks, root):
    if not toks or toks[0] != "rm":
        return None
    flags = "".join(t[1:] for t in toks[1:] if t.startswith("-") and not t.startswith("--"))
    long_flags = [t for t in toks[1:] if t.startswith("--")]
    recursive = "r" in flags or "R" in flags or "--recursive" in long_flags
    if not recursive:
        return None
    for target in (t for t in toks[1:] if not t.startswith("-")):
        expanded = os.path.expanduser(os.path.expandvars(target))
        if expanded in ("/", "~", os.path.expanduser("~"), "*", ".", ".."):
            return (DENY, f"[Okeanos] `rm -r {target}` apaga demais. Remova caminhos específicos dentro do repositório.")
        absolute = os.path.normpath(expanded if os.path.isabs(expanded) else os.path.join(root or os.getcwd(), expanded))
        if root and not under(absolute, root) and not expanded.startswith("/tmp/"):
            return (DENY, f"[Okeanos] `rm -r` fora do repositório ({target}). Se for intencional, o usuário roda o comando.")
    return None


def secret_types(text):
    """Names of the secret kinds found in text (never the values)."""
    return [name for name, pat in SECRET_PATTERNS if re.search(pat, text)]


def is_env_file(rel):
    return bool(re.search(r"(^|/)\.env(\.[^/]*)?$", rel)) and not re.search(r"\.(example|sample|template)$", rel)


def added_lines(diff):
    """[(path, line)] for the lines a `git diff -U0` adds (deleted files have none)."""
    out, current = [], None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("+") and current:
            out.append((current, line[1:]))
    return out


def scan_secrets(root):
    """Scan what a commit could include: tracked changes vs HEAD plus untracked files."""
    diff = git(root, "diff", "HEAD", "-U0", "--no-color", timeout=20) or ""
    findings = [f"{rel}: {name}" for rel, line in added_lines(diff) for name in secret_types(line)]
    untracked = (git(root, "ls-files", "--others", "--exclude-standard") or "").splitlines()
    for rel in untracked[:500]:
        if is_env_file(rel):
            findings.append(f"{rel}: arquivo .env não ignorado pelo git")
            continue
        try:
            full = os.path.join(root, rel)
            if os.path.getsize(full) > BIG_FILE_BYTES:
                continue
            with open(full, errors="ignore") as f:
                text = f.read()
        except Exception:  # noqa: BLE001
            continue
        findings += [f"{rel}: {name}" for name in secret_types(text)]
    return sorted(set(findings))


def bash_write_targets(segment, toks):
    """Paths a shell segment writes, moves or deletes (best effort)."""
    targets = [m.group(1) for m in re.finditer(r"(?:^|[^<>&0-9])>>?\s*([^\s;&|<>]+)", segment)]
    if not toks:
        return targets
    tool, args = toks[0], toks[1:]
    if tool == "sed" and any(a == "--in-place" or a.startswith("-i") for a in args):
        targets += [a for a in args if not a.startswith("-")][1:]
    elif tool == "perl" and any(a.startswith("-") and "i" in a for a in args):
        targets += [a for a in args if not a.startswith("-")][1:]
    elif tool == "awk" and "inplace" in args:
        targets += [a for a in args if not a.startswith("-") and a != "inplace"][1:]
    elif tool in ("tee", "truncate", "rm", "touch", "shred", "unlink"):
        targets += [a for a in args if not a.startswith("-")]
    elif tool in ("mv", "cp", "ln", "install", "rsync") and args:
        plain = [a for a in args if not a.startswith("-")]
        targets += plain if tool == "mv" else plain[-1:]
    elif tool == "dd":
        targets += [a[3:] for a in args if a.startswith("of=")]
    elif tool == "git" and args[:1] in (["rm"], ["mv"]):
        targets += [a for a in args[1:] if not a.startswith("-")]
    return targets


def repo_targets(root, cwd, targets):
    """The repo-relative paths among a shell segment's targets."""
    for target in targets:
        hit = repo_file(root, os.path.join(cwd or root, target))
        if hit:
            yield hit[1]


def committed_tests_touched(root, cwd, targets):
    checks = load_checks(root)
    return sorted({rel for rel in repo_targets(root, cwd, targets) if is_test(rel, checks) and committed(root, rel)})


def ruler_touched(root, cwd, targets):
    """True if the shell targets include the committed checks.json."""
    return any(rel == RULER for rel in repo_targets(root, cwd, targets)) and committed(root, RULER)


# ---------------------------------------------------------------------------
# approvals belong to the human: the agent never grants them to itself
# ---------------------------------------------------------------------------

HUMAN_ONLY = ("[Okeanos] aprovações são do humano. Só o usuário roda `okeanos aprovar`/`revogar`/`codex-confiar`, "
              "no terminal dele, e ninguém além da CLI escreve no estado do Okeanos ({what}). Peça ao usuário e espere.")
# Subcommands that grant trust: approving an action, revoking one, trusting the Codex hooks.
APPROVAL_SUBCOMMANDS = ("aprovar", "revogar", "codex-confiar")
_APPROVAL_ALT = "|".join(map(re.escape, APPROVAL_SUBCOMMANDS))
# Tools that run a command line given as an argument or on stdin (including pseudo-terminal wrappers).
COMMAND_RUNNERS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "eval", "xargs", "script", "unbuffer",
                   "expect", "socat", "su", "runuser", "setsid", "nohup", "env", "timeout", "watch",
                   "tmux", "screen", "dtach", "abduco", "nice", "ionice", "stdbuf", "chrt", "sudo", "doas",
                   "busybox", "parallel", "flock", "chroot", "nsenter", "unshare", "bwrap", "firejail", "at", "batch"}
# Interpreters that run code given as an argument, a file or a heredoc.
INTERPRETERS = re.compile(r"(python|pypy|node|nodejs|deno|bun|perl|ruby|php|lua|luajit|tclsh|wish|osascript|pwsh|"
                          r"powershell|Rscript|julia|groovy|jshell|elixir|erl|swift|awk|gawk)[\d.]*")
# Programs that give a command a pseudo-terminal (the TTY check in the CLI is what they defeat).
PTY_PROGRAMS = {"script", "expect", "unbuffer", "tmux", "screen", "dtach", "abduco", "empty", "ptyrun"}
PTY_CALL = re.compile(r"\bpty\.(spawn|fork)\b|\bopenpty\b|\bforkpty\b|\bposix_openpt\b|node-pty|\bpexpect\b|"
                      r"\bptyprocess\b|\bIO::Pty\b|\bPTY\.spawn\b|\bExpect\.spawn\b")
STATE_READERS = {"cat", "less", "more", "head", "tail", "ls", "jq", "grep", "rg", "wc", "stat", "file", "diff",
                 "git", "echo", "printf"}  # their writes go through redirects, which are checked above
STATE_MENTION = re.compile(r"(^|[^A-Za-z0-9_])\.git/(okeanos|hooks)(/|\b)|okeanos/approvals\.json")
# "okeanos [up to 3 args] aprovar": the CLI and its subcommand close together, not a project path
# that happens to contain "okeanos" and the word "aprovar" somewhere later in the line.
APPROVAL_TEXT = re.compile(r"okeanos[^\s;&|]*['\"]?\s+(\S+\s+){0,3}?['\"]?(" + _APPROVAL_ALT + r")\b")
# The okeanos CLI named in any quoting (bin/okeanos, 'okeanos', okeanos.py, okeanos_engine, user_cli),
# but not a path that merely contains the word (okeanos-demo, test_user_cli.py).
OKEANOS_CLI = re.compile(r"(?<![\w.-])(okeanos(\.py)?(?![\w.-])|okeanos_engine(?!\w)|user_cli(?!\w))")
# What only the human may do with the CLI: approve, revoke, uninstall hooks.
HUMAN_SUBCOMMAND = re.compile(r"(?<![\w-])(" + _APPROVAL_ALT + r")(?![\w-])|--uninstall\b")
# The variables the CLI reads to recognise an agent shell (user_cli.AGENT_SESSION_VARS, by prefix).
AGENT_VAR = r"(CLAUDECODE|CLAUDE_CODE_\w+|CODEX_\w+|CURSOR_AGENT|CURSOR_\w+|COPILOT_\w+)"
CLEARS_AGENT_ENV = re.compile(
    r"(?<![\w-])env\s+(\S+\s+)*?(-u\s*|--unset[=\s]+)" + AGENT_VAR + r"\b"   # env -u CLAUDECODE
    r"|(?<![\w-])env\s+(\S+\s+)*?(-i|--ignore-environment|-)(\s|$)"          # env -i: the whole environment
    r"|\bunset\s+(-v\s+)?(\w+\s+)*?" + AGENT_VAR + r"\b"                     # unset CLAUDECODE
    r"|(?<![\w$])" + AGENT_VAR + r"=(?=\s|$|''|\"\")")                       # CLAUDECODE= cmd
# Commands that only produce text a runner might read on stdin (echo '...' | sh).
TEXT_PRODUCERS = {"echo", "printf", "cat", "yes"}
# Project hook files: once they hold Okeanos entries, only the human (or the installer) changes them.
HOOK_FILE = re.compile(r"(^|/)(\.codex/hooks\.json|\.cursor/hooks\.json|\.cursor/rules/okeanos\.mdc|"
                       r"\.github/hooks/[^/]+)$")
HOOK_MENTION = re.compile(r"\.codex/hooks\.json|\.cursor/hooks\.json|\.cursor/rules/okeanos\.mdc|\.github/hooks\b")
PROJECT_HOOK_FILES = (os.path.join(".codex", "hooks.json"), os.path.join(".cursor", "hooks.json"),
                      os.path.join(".cursor", "rules", "okeanos.mdc"))
MODE_CHANGERS = {"chmod", "chown", "chgrp", "chattr", "setfacl"}


def okeanos_program(tok):
    """True if a token names the okeanos CLI (any path, inside x=$(...) or backticks)."""
    name = os.path.basename(re.split(r"[=(`'\"]", tok)[-1])
    return bool(re.fullmatch(r"okeanos(\.py)?", name)) or name.startswith("okeanos_engine")


def runs_approval(toks, depth=0):
    for i, tok in enumerate(toks):
        if okeanos_program(tok):
            rest = [t.strip(")`'\"") for t in toks[i + 1:]]
            if any(t in APPROVAL_SUBCOMMANDS for t in rest) or "--uninstall" in rest:
                return True
    plain = strip_env_prefix(toks)
    if depth < 3 and plain and os.path.basename(plain[0]) in COMMAND_RUNNERS:
        for tok in plain[1:]:
            if any(ch.isspace() for ch in tok):
                if any(runs_approval(tokens(seg), depth + 1) for seg in split_segments(tok)):
                    return True
    return False


def program(toks):
    plain = strip_env_prefix(toks)
    return os.path.basename(plain[0]) if plain else ""


def runs_code(name):
    return name in COMMAND_RUNNERS or bool(INTERPRETERS.fullmatch(name))


def human_cli_through_runner(segments):
    """An interpreter or runner whose code mentions the okeanos CLI and a human-only subcommand.
    Looks at the runner's own segment, a text producer piped into it and its heredoc body,
    never at unrelated parts of the line (a project path with "okeanos" and "aprovar" far away)."""
    for i, seg in enumerate(segments):
        if not runs_code(program(tokens(seg))):
            continue
        scope = [seg]
        if i > 0 and program(tokens(segments[i - 1])) in TEXT_PRODUCERS:
            scope.append(segments[i - 1])
        if "<<" in seg:
            scope += segments[i + 1:]
        text = "\n".join(scope)
        if APPROVAL_TEXT.search(text) or (OKEANOS_CLI.search(text) and HUMAN_SUBCOMMAND.search(text)):
            return True
    return False


def spawns_pty(segments):
    for seg in segments:
        toks = tokens(seg)
        if program(toks) in STATE_READERS:
            continue  # git commit -m '... pty.spawn ...' only talks about it
        if PTY_CALL.search(seg):
            return True
        names = {os.path.basename(t) for t in toks}
        if names & PTY_PROGRAMS or ("socat" in names and re.search(r"\bpty\b", seg)):
            return True
    return False


def under(path, directory):
    """path is directory or inside it. normcase: on Windows C:\\X and c:/x are the same place."""
    path = os.path.normcase(os.path.normpath(path))
    directory = os.path.normcase(os.path.normpath(directory))
    return path == directory or path.startswith(directory.rstrip(os.sep) + os.sep)


def state_dirs(root):
    """Every place Okeanos keeps state: <git-common-dir>/okeanos, the TMPDIR fallback for the repo,
    and the fallback root itself (<tmp>/okeanos, for any repo)."""
    dirs = [approvals.state_dir(root), fallback_dir(root)] if root else []
    tmp = tempfile.gettempdir()
    dirs += [os.path.join(tmp, "okeanos"), os.path.join(os.path.realpath(tmp), "okeanos"), "/tmp/okeanos"]
    return list(dict.fromkeys(os.path.normpath(d) for d in dirs if d))


def mentions_state(seg, dirs):
    if STATE_MENTION.search(seg):
        return True
    # On Windows a command may spell C:\x\okeanos as C:/x/okeanos (or mix both), and /tmp/okeanos
    # normalizes to \tmp\okeanos: any separator matches any separator.
    flags = re.I if os.name == "nt" else 0
    return any(re.search(r"[/\\]".join(re.escape(p) for p in re.split(r"[/\\]", d)) + r"([/\\]|$|[\s'\"):;,\]])",
                         seg, flags) for d in dirs)


def touches_okeanos_state(path, dirs):
    """Okeanos state (git dir and TMPDIR fallback) and the git hooks dir: all belong to the human."""
    path = os.path.normpath(path)
    return any(under(path, d) for d in dirs) or bool(re.search(r"(^|[/\\])\.git[/\\](okeanos|hooks)([/\\]|$)", path))


def okeanos_hook_file(path):
    """A project hook file (Codex, Cursor, Copilot) that exists and holds Okeanos entries."""
    if not HOOK_FILE.search(path.replace(os.sep, "/")) or not os.path.isfile(path):
        return False
    try:
        with open(path, errors="ignore") as f:
            return "okeanos" in f.read(1_000_000).lower()
    except OSError:
        return False


def project_hook_files(root):
    """The repo's hook files that hold Okeanos entries."""
    if not root:
        return []
    found = [os.path.join(root, rel) for rel in PROJECT_HOOK_FILES]
    gh = os.path.join(root, ".github", "hooks")
    try:
        found += [os.path.join(gh, name) for name in sorted(os.listdir(gh))]
    except OSError:
        pass
    return [p for p in found if okeanos_hook_file(p)]


def touches_hook_file(path, root):
    """path is an Okeanos hook file, or a directory holding one (rm -r .codex)."""
    path = os.path.normpath(path)
    return okeanos_hook_file(path) or any(under(p, path) for p in project_hook_files(root))


def bypasses_git_hooks(toks):
    """git config core.hooksPath <value> or git -c core.hooksPath=... (reads such as --get are fine)."""
    plain = strip_env_prefix(toks)
    if not plain or os.path.basename(plain[0]) != "git":
        return False
    args = plain[1:]
    if any(a.lower().startswith("core.hookspath=") for a in args):
        return True
    if "config" in args:
        rest = args[args.index("config") + 1:]
        reading = any(a in ("--get", "--get-all", "--get-regexp", "-l", "--list", "--show-origin") for a in rest)
        keys = [a for a in rest if not a.startswith("-")]
        return bool(keys) and keys[0].lower() == "core.hookspath" and len(keys) > 1 and not reading
    return False


def mode_targets(toks):
    """Paths chmod/chown/chattr... change (after the mode or owner argument)."""
    if not toks or os.path.basename(toks[0]) not in MODE_CHANGERS:
        return []
    return [a for a in toks[1:] if not a.startswith("-")][1:]


def self_approval(event, ctx):
    """A deny reason if the shell command approves, revokes, uninstalls, or writes Okeanos state or hooks."""
    command = event.command
    dirs = state_dirs(ctx.root)
    cwd = event.cwd or ctx.root or os.getcwd()
    segments = split_segments(command)
    hook_files = project_hook_files(ctx.root)
    for seg in segments:
        toks = tokens(seg)
        if runs_approval(toks):
            return HUMAN_ONLY.format(what="aprovação pelo agente")
        if bypasses_git_hooks(toks):
            return HUMAN_ONLY.format(what="git hooks")
        plain = strip_env_prefix(toks)
        for target in bash_write_targets(seg, plain) + mode_targets(plain):
            full = os.path.expanduser(os.path.expandvars(target))
            full = full if os.path.isabs(full) else os.path.join(cwd, full)
            if touches_okeanos_state(full, dirs) or touches_hook_file(full, ctx.root):
                return HUMAN_ONLY.format(what=target)
        reader = bool(plain) and os.path.basename(plain[0]) in STATE_READERS
        if plain and not reader and mentions_state(seg, dirs):
            return HUMAN_ONLY.format(what="estado do Okeanos")
        if plain and not reader and hook_files and HOOK_MENTION.search(seg):
            return HUMAN_ONLY.format(what="hooks do Okeanos no projeto")
    # The CLI run where its own checks can't see the agent: as code inside an interpreter or runner,
    # in a pseudo-terminal (defeats the TTY check), in a cleaned environment (defeats the
    # agent-variable check).
    if human_cli_through_runner(segments):
        return HUMAN_ONLY.format(what="aprovação pelo agente")
    if OKEANOS_CLI.search(command):
        if spawns_pty(segments):
            return HUMAN_ONLY.format(what="okeanos num pseudo-terminal")
        if CLEARS_AGENT_ENV.search(command) or any(
                INTERPRETERS.fullmatch(program(tokens(seg))) and re.search(r"\b" + AGENT_VAR + r"\b", seg)
                for seg in segments):
            return HUMAN_ONLY.format(what="okeanos sem as variáveis da sessão de agente")
    return None


def resolve_asks(asks, ctx):
    """asks: [(targets, reason)]. Approved targets drop out; returns the Decision."""
    root = ctx.root
    live = approvals.active(root) if root else {}
    pending, approved = [], []
    for targets, reason in asks:
        if targets and all(t in live for t in targets):
            approved += targets
        else:
            pending.append((targets, reason))
    if not pending:
        if approved:
            ctx.log(f"{LABELS[ctx.event.tool]}:approved", " ".join(dict.fromkeys(approved)))
        return Decision()
    wanted = list(dict.fromkeys(t for targets, _ in pending for t in targets if t not in live))
    text = "\n".join(reason for _, reason in pending)
    return Decision(ASK, text + ("\n" + approvals.how_to(wanted) if wanted else ""), targets=wanted)


LABELS = {SHELL: "pre-bash", EDIT: "pre-edit", WRITE: "pre-edit", MULTI_EDIT: "pre-edit"}


def pre_shell(event, ctx):
    root, command = ctx.root, event.command
    if not command:
        return Decision()
    denied = self_approval(event, ctx)
    if denied:
        return Decision(DENY, denied)
    live = approvals.active(root) if root else {}
    asks = []
    for seg in split_segments(command):
        toks = strip_env_prefix(tokens(seg))
        for check in (lambda t: check_git(t, root), check_cli_publish, lambda t: check_rm(t, root)):
            result = check(toks)
            if result and result[0] == DENY:
                return Decision(DENY, result[1])
            elif result:
                asks.append(([approvals.PUSH], result[1]))
        if root:
            touched = committed_tests_touched(root, event.cwd, bash_write_targets(seg, toks))
            pending = [t for t in touched if t not in live]
            if touched:
                asks.append((touched, "[Okeanos] este comando escreve, move ou apaga teste(s) já commitado(s): "
                             + ", ".join(pending or touched) + ". Testes commitados são o contrato: mudar exige a sua aprovação. "
                             "Adicionar testes novos não pede; prefira a ferramenta Edit para mudanças pontuais."))
        if root and ruler_touched(root, event.cwd, bash_write_targets(seg, toks)):
            asks.append(([RULER], RULER_SHELL))
        if root and toks[:2] == ["git", "commit"]:
            secrets = scan_secrets(root)
            if secrets:
                return Decision(DENY, "[Okeanos] possível segredo no que seria commitado:\n- " + "\n- ".join(secrets[:10])
                                + "\nTire o segredo do código (variável de ambiente, .gitignore) antes de commitar.")
        for eco, name in package_requests(toks)[:5]:
            result = check_package(eco, name)
            if result and result[0] == DENY:
                return Decision(DENY, result[1])
            elif result:
                asks.append(([approvals.PACKAGE_PREFIX + name], result[1]))
    return resolve_asks(asks, ctx)


# ---------------------------------------------------------------------------
# pre_tool / edit, write, multi_edit: committed tests are the contract
# ---------------------------------------------------------------------------

TEST_DEF = re.compile(
    r"\b(test|it|describe|context|scenario)(\.each)?\s*\(|\bdef test_|\bfunc Test|@Test\b|#\[test\]|\bclass Test"
)


def significant(text):
    return [l.strip() for l in text.splitlines() if l.strip()]


def norm_code(text):
    """Formatting-insensitive form: no whitespace, no trailing commas, one quote style.
    A formatter splitting an assertion over several lines doesn't change it."""
    s = re.sub(r"\s+", "", text).replace("'", '"')
    return re.sub(r",([)\]}])", r"\1", s)


def protected_lines_removed(old_text, new_text):
    """Assertion or test-definition lines present before and gone (not just reformatted) after the edit."""
    remaining = norm_code(new_text)
    return [l for l in significant(old_text)
            if (ASSERTION.search(l) or TEST_DEF.search(l)) and norm_code(l) not in remaining]


def weakened_test_lines(old_text, new_text):
    """Lines that remove or alter assertions/test cases, or newly skip tests, going from old to new."""
    before = set(significant(old_text))
    skipped = [l for l in significant(new_text) if SKIP_MARKERS.search(l) and l not in before]
    return protected_lines_removed(old_text, new_text) + skipped


def repo_file(root, path):
    """(full, rel) for a path inside the repo, else None."""
    full = os.path.normpath(path if os.path.isabs(path) else os.path.join(root, path))
    if full == os.path.normpath(root) or not under(full, root):
        return None
    # git paths and the test patterns use "/", whatever the OS.
    return full, os.path.relpath(full, root).replace(os.sep, "/")


def pre_edit(event, ctx):
    root = ctx.root
    if event.file_path:
        base = event.cwd or root or os.getcwd()
        full = os.path.expanduser(event.file_path)
        full = full if os.path.isabs(full) else os.path.join(base, full)
        if touches_okeanos_state(full, state_dirs(root)) or touches_hook_file(full, root):
            return Decision(DENY, HUMAN_ONLY.format(what=event.file_path))
    if not root:
        return Decision()
    target = repo_file(root, event.file_path) if event.file_path else None
    if not target:
        return Decision()
    full, rel = target
    if rel == RULER:
        return pre_edit_ruler(event, ctx, full)
    if not is_test(rel, load_checks(root)):
        return Decision()
    if not committed(root, rel):
        return Decision()  # not committed yet: still being written
    if event.tool == WRITE:
        try:
            with open(full, errors="ignore") as f:
                pairs = [(f.read(), event.content or "")]
        except Exception:  # noqa: BLE001
            return Decision()
    else:
        pairs = list(event.edits)
    weakened = [l for old, new in pairs for l in weakened_test_lines(old, new)]
    if weakened:
        detail = "\n".join(f"- {l[:100]}" for l in weakened[:5])
        return resolve_asks([([rel], f"[Okeanos] `{rel}` é um teste já commitado, e esta edição altera, remove ou desliga "
                                     f"asserções ou casos de teste:\n{detail}\nTestes commitados são o contrato: mudar exige a sua aprovação. "
                                     "Adicionar testes e mexer em imports ou helpers não pede.")], ctx)
    return Decision()


# ---------------------------------------------------------------------------
# pre_tool / edit, write, multi_edit: the committed checks.json is the ruler
# ---------------------------------------------------------------------------

RULER = "docs/agents/checks.json"
RULER_LISTS = ("onDone", "onEdit")
RULER_FIELDS = ("cmd", "ext", "timeout", "paths")  # what a check does; its name is only a label
RULER_SHELL = ("[Okeanos] este comando escreve, move ou apaga a régua de qualidade commitada (" + RULER + "). "
               "Pelo shell não dá para ver se ela fica mais frouxa: mudar exige a sua aprovação. "
               "Para acrescentar checagens ou baixar o maxChangedLines, edite o arquivo com a ferramenta de edição, "
               "que não pede.")
MAX_VARIANTS = 8
MAX_LISTED = 8  # items shown in one notice


def ruler_loosening(old_text, new_text):
    """How new_text loosens the committed checks.json old_text: [] if it doesn't.

    Loosening: invalid JSON or not an object; an onDone/onEdit entry gone or with another cmd, ext,
    timeout or paths (entries match by those fields, in any order; renaming is fine); maxChangedLines raised,
    not an integer, or removed when the HEAD had one; a testPatterns entry gone.
    """
    try:
        new = json.loads(new_text)
    except ValueError:
        return ["o novo conteúdo não é JSON válido"]
    if not isinstance(new, dict):
        return ["o novo conteúdo não é um objeto JSON"]
    try:
        old = json.loads(old_text)
    except ValueError:
        old = {}
    old = old if isinstance(old, dict) else {}

    def as_list(data, key):
        value = data.get(key)
        return value if isinstance(value, list) else []

    def entry_key(entry):
        what = {f: entry.get(f) for f in RULER_FIELDS} if isinstance(entry, dict) else entry
        return json.dumps(what, sort_keys=True)

    found = []
    for name in RULER_LISTS:
        left = [entry_key(e) for e in as_list(new, name)]
        for entry in as_list(old, name):
            key = entry_key(entry)
            if key in left:
                left.remove(key)
            else:
                cmd = entry.get("cmd") if isinstance(entry, dict) else entry
                found.append(f"{name}: `{cmd}` removido ou alterado (cmd, ext, timeout ou paths)")
    old_limit = old.get("maxChangedLines", DEFAULT_MAX_LINES)
    old_limit = old_limit if isinstance(old_limit, int) and not isinstance(old_limit, bool) else DEFAULT_MAX_LINES
    if "maxChangedLines" in new:
        limit = new["maxChangedLines"]
        if not isinstance(limit, int) or isinstance(limit, bool):
            found.append(f"maxChangedLines deixa de ser um número inteiro ({limit!r})")
        elif limit > old_limit:
            found.append(f"maxChangedLines sobe de {old_limit} para {limit}")
    elif "maxChangedLines" in old:
        found.append("maxChangedLines removido")
    patterns = as_list(new, "testPatterns")
    found += [f"testPatterns: `{p}` removido" for p in as_list(old, "testPatterns") if p not in patterns]
    return found


def apply_edits(text, edits):
    """Every text the (old, new) replacements could produce, or None if one doesn't apply.

    A text found once is replaced there; found more than once, both the first occurrence and all of
    them are tried (an editor's replace-all, a patch's first match)."""
    texts = [text]
    for old, new in edits:
        if not old:
            return None
        produced = []
        for t in texts:
            count = t.count(old)
            if not count:
                return None
            produced.append(t.replace(old, new))
            if count > 1:
                produced.append(t.replace(old, new, 1))
        texts = list(dict.fromkeys(produced))
        if len(texts) > MAX_VARIANTS:
            return None
    return texts


def pre_edit_ruler(event, ctx, full):
    root = ctx.root
    head = git(root, "show", f"HEAD:{RULER}")
    if head is None:
        return Decision()  # not committed yet: the onboard is still writing it
    if event.tool == WRITE:
        news = [event.content or ""]
    else:
        current = file_text(root, RULER) if os.path.exists(full) else head
        news = apply_edits(current, event.edits)
    if news is None:
        found = ["a edição não se aplica ao arquivo atual, então não dá para conferir o resultado"]
    else:
        found = list(dict.fromkeys(note for new in news for note in ruler_loosening(head, new)))
    if not found:
        return Decision()
    detail = "\n".join(f"- {note}" for note in found[:MAX_LISTED])
    return resolve_asks([([RULER], f"[Okeanos] `{RULER}` é a régua de qualidade commitada (definição de pronto), "
                                   f"e esta mudança a afrouxa:\n{detail}\nAfrouxar a régua exige a sua aprovação. "
                                   "Acrescentar checagens, apertar o maxChangedLines ou acrescentar testPatterns não pede.")], ctx)


# ---------------------------------------------------------------------------
# post_tool: per-file format and lint
# ---------------------------------------------------------------------------

def post_edit(event, ctx):
    root = ctx.root
    target = repo_file(root, event.file_path) if event.file_path else None
    if not target or not os.path.exists(target[0]):
        return Decision()
    rel = target[1]
    failures = []
    for check in load_checks(root).get("onEdit", []):
        exts = check.get("ext") or []
        if exts and not any(rel.endswith(e) for e in exts):
            continue
        cmd = check.get("cmd", "").replace("{file}", shlex.quote(rel))
        if not cmd:
            continue
        code, out = run(cmd, root, timeout=int(check.get("timeout", 30)), shell=True)
        if code != 0:
            failures.append(f"[{check.get('name', 'check')}] `{cmd}` falhou:\n{tail(out, 25)}")
    if failures:
        ctx.log("post-edit:fail", rel)
        return Decision(BLOCK, "[Okeanos] verificação por edição em " + rel + ":\n\n" + "\n\n".join(failures))
    return Decision()


# ---------------------------------------------------------------------------
# stop: definition of done
# ---------------------------------------------------------------------------

# A changed file larger than this that isn't a test (a generated graph, a dump, a bundle) stays out of
# every diff the stop reads, the line count included: diffing a 38 MB staged graph.json on every stop
# cost 34 s a turn. The user is told once which files were left out.
BIG_FILE_BYTES = 1_000_000


class SessionChanges:
    """What changed since base, read from git once per stop and shared by every report."""

    def __init__(self, root, base, checks):
        self.root, self.base, self.checks = root, base, checks
        self._raw = self._big = self._numstat = self._diff = None
        self.untracked = [f for f in (git(root, "ls-files", "--others", "--exclude-standard") or "").splitlines() if f]

    def files(self):
        files = set(self.untracked)
        if self.base:
            files.update((git(self.root, "diff", "--name-only", self.base) or "").splitlines())
        files.update((git(self.root, "diff", "--name-only", "HEAD") or "").splitlines())
        return sorted(f for f in files if f)

    def raw(self):
        """[(fields, path)] of `git diff --raw`: fields are old_mode new_mode old_blob new_blob status."""
        if self._raw is None:
            out = git(self.root, "diff", "--raw", "--no-renames", self.base or "HEAD", timeout=20) or ""
            self._raw = [(meta.lstrip(":").split(), rel) for meta, _, rel in (l.partition("\t") for l in out.splitlines())]
        return self._raw

    def big(self):
        """Changed tracked files over BIG_FILE_BYTES on disk that aren't tests."""
        if self._big is None:
            self._big = []
            for _, rel in self.raw():
                try:
                    large = os.path.getsize(os.path.join(self.root, rel)) > BIG_FILE_BYTES
                except OSError:
                    large = False
                if large and not is_test(rel, self.checks):
                    self._big.append(rel)
        return self._big

    def numstat(self):
        """[(added, removed, path)] of the tracked changes; added/removed are None for binary files."""
        if self._numstat is None:
            self._numstat = []
            out = git(self.root, "diff", "--numstat", self.base or "HEAD", *pathspec_without(self.big())) or ""
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    a, r = (int(parts[0]), int(parts[1])) if parts[0].isdigit() and parts[1].isdigit() else (None, None)
                    self._numstat.append((a, r, parts[2]))
        return self._numstat

    def diff(self):
        if self._diff is None:
            self._diff = session_diff(self.root, self.base, exclude=self.big()) if self.base else {}
        return self._diff

    def fingerprint(self):
        """Changes whenever HEAD, the index or a changed file does, without reading the file contents:
        git's blob ids for what it already hashed, size and mtime for the rest."""
        h = hashlib.sha256()
        h.update((git(self.root, "rev-parse", "HEAD") or "").encode())
        on_disk = list(self.untracked)
        for fields, rel in self.raw():
            h.update(f"{' '.join(fields)}\t{rel}\n".encode())
            if len(fields) >= 4 and set(fields[3]) == {"0"}:  # not hashed yet: changed in the worktree
                on_disk.append(rel)
        for rel in sorted(on_disk):
            try:
                st = os.stat(os.path.join(self.root, rel))
                h.update(f"{rel}\0{st.st_size}\0{st.st_mtime_ns}\n".encode())
            except OSError:
                h.update(f"{rel}\0gone\n".encode())
        return h.hexdigest()


def tamper_report(changes):
    root, base, checks = changes.root, changes.base, changes.checks
    if not base:
        return []
    notes, deleted = [], set()
    for line in (git(root, "diff", "--name-status", base) or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].startswith("D") and is_test(parts[1], checks):
            notes.append(f"teste apagado: {parts[1]}")
            deleted.add(parts[1])
    gone_by_file = []
    for rel, (added, removed) in changes.diff().items():
        if rel in deleted or not is_test(rel, checks):
            continue
        added = [t.strip() for _, t in added]
        notes += [f"teste desligado (skip/only) em {rel}: {body[:80]}" for body in added if SKIP_MARKERS.search(body)]
        now = norm_code("\n".join(added))
        gone = [t for _, t in removed if ASSERTION.search(t) and norm_code(t) not in now]
        if gone:
            gone_by_file.append(f"{len(gone)} asserção(ões) removida(s) ou alterada(s) em {rel}")
    return notes + gone_by_file


def suppression_report(changes):
    if not changes.base:
        return []
    notes = [f"supressão nova em {rel}: {t.strip()[:80]}"
             for rel, (added, _) in changes.diff().items() if not is_doc(rel)
             for _, t in added if SUPPRESSION.search(t)]
    return notes[:10]


def changed_lines(changes):
    return sum(a + r for a, r, path in changes.numstat()
               if a is not None and not re.search(LOCKFILES, path) and not is_doc(path))


# ---------------------------------------------------------------------------
# stop: loosened quality configs, stubs and empty catches (told to the user once, never blocks)
# ---------------------------------------------------------------------------

TS_CONFIG = re.compile(r"(^|/)[jt]sconfig[^/]*\.json$")
ESLINT_CONFIG = re.compile(r"(^|/)(\.eslintrc(\.(json|js|cjs|mjs|ya?ml))?|eslint\.config\.[cm]?[jt]s|biome\.jsonc?)$")
LINT_CONFIG = re.compile(r"(^|/)(pyproject\.toml|setup\.cfg|tox\.ini|\.flake8|\.?mypy\.ini|\.?ruff\.toml|\.?pylintrc|"
                         r"\.coveragerc|\.golangci\.(ya?ml|toml))$")
COVERAGE_CONFIG = re.compile(r"(^|/)((jest|vitest|vite)\.config\.[cm]?[jt]s|jest\.config\.json|package\.json|"
                             r"\.nycrc(\.json|\.ya?ml)?|\.c8rc(\.json)?)$")
DATA_FILE = re.compile(r"\.(json|jsonc|ya?ml|toml|ini|cfg|lock|csv|tsv|xml|svg|html?|css|scss|snap)$")
# Booleans whose false (or removal, when they were true) turns a type checker or linter down.
STRICT_KEY = re.compile(r"strict\w*|alwaysStrict|noImplicit\w+|noUnused\w+|noFallthroughCasesInSwitch|"
                        r"noUncheckedIndexedAccess|exactOptionalPropertyTypes|useUnknownInCatchVariables|"
                        r"noPropertyAccessFromIndexSignature|disallow_\w+|check_untyped_defs|no_implicit_\w+|warn_\w+")
# Booleans whose true turns it down.
LOOSE_KEY = re.compile(r"ignore_errors|allowUnreachableCode|allowUnusedLabels|suppressImplicitAnyIndexErrors")
BOOL_LINE = re.compile(r"""^\s*["']?(?P<key>[\w.-]+)["']?\s*[=:]\s*(?P<val>true|false|yes|no|on|off|1|0)\s*,?\s*(#.*|//.*)?$""",
                       re.I)
TRUE = ("true", "yes", "on", "1")
LINT_OFF = re.compile(r"""^\s*["']?(?P<rule>[@\w][\w@/.-]*)["']?\s*:\s*\[?\s*(["']?off["']?|0)\s*([,\]}]|$|#|//)""")
KEY_LINE = re.compile(r"""^\s*["']?(?P<key>[\w.*/-]+)["']?\s*[=:]""")
SECTION = re.compile(r"^\s*\[+(?P<name>[^\]]+)\]+\s*$")
IGNORE_KEY = re.compile(r"(^|[-_])((per[-_]file[-_])?ignores?|disable(d|[-_]error[-_]codes?)?)$", re.I)
ITEM = re.compile(r"[A-Za-z0-9_][\w./*-]*")
# (label, pattern with the number, file filter or None for any file, True when a higher number is looser)
LIMITS = [
    ("`fail_under`", re.compile(r"fail[-_]under[\"']?\s*(?:[=:]\s*|\s+)(-?\d+(?:\.\d+)?)"), None, False),
    ("`--max-warnings`", re.compile(r"--max-warnings(?:=|\s+)(-?\d+)"), None, True),
] + [(f"cobertura `{key}`", re.compile(r"""(?<![\w-])["']?""" + key + r"""["']?\s*:\s*(\d+(?:\.\d+)?)"""),
      COVERAGE_CONFIG, False) for key in ("branches", "functions", "lines", "statements")]

STUB = re.compile(r"\bTODO\b\W{0,3}implement(ed)?\b|\braise\s+NotImplementedError\b|"
                  r"\bthrow\s+new\s+Error\(\s*[\"'`]not\s+(yet\s+)?implemented|\bNotImplementedException\b|"
                  r"\bunimplemented!\s*\(|\btodo!\s*\(|\bpanic\(\s*\"not\s+(yet\s+)?implemented", re.I)
EMPTY_CATCH = re.compile(r"\bcatch\s*(\([^)]*\))?\s*\{\s*\}|\.catch\(\s*(\(\s*\w*\s*\)|\w+)\s*=>\s*\{\s*\}\s*\)")
OPEN_CATCH = re.compile(r"\bcatch\s*(\([^)]*\))?\s*\{\s*$")
PY_DEF = re.compile(r"^(?P<ind>\s*)(async\s+)?def\s+(?P<name>\w+)")
PY_EXCEPT = re.compile(r"^(?P<ind>\s*)except\b[^:]*:\s*(?P<rest>.*)$")
ABSTRACT = re.compile(r"@(abc\.)?(abstractmethod|overload)\b|@typing\.overload\b")


def pathspec_without(paths):
    """git pathspec arguments for "everything but these paths" ([] when there's nothing to leave out)."""
    return ["--", "."] + [f":(exclude,literal){p}" for p in paths] if paths else []


def session_diff(root, base, exclude=()):
    """{path: (added, removed)} of the tracked changes since base, uncommitted included,
    each a list of (line number, text): new numbering for added lines, old for removed ones.
    Paths in exclude are left out of the diff git produces."""
    files, added, removed, old_n, new_n = {}, None, None, 0, 0
    old_path = None
    for line in (git(root, "diff", base, "-U0", "--no-color", "--no-ext-diff", *pathspec_without(exclude),
                     timeout=20) or "").splitlines():
        if line.startswith("--- "):
            old_path = line[6:] if line.startswith("--- a/") else None
        elif line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else old_path
            added, removed = files.setdefault(path, ([], [])) if path else (None, None)
        elif line.startswith("@@"):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            if m:
                old_n, new_n = int(m.group(1)), int(m.group(2))
        elif added is not None and line.startswith("+"):
            added.append((new_n, line[1:]))
            new_n += 1
        elif added is not None and line.startswith("-"):
            removed.append((old_n, line[1:]))
            old_n += 1
    return files


def norm_line(text):
    """norm_code for one diff line, also ignoring the trailing comma a reordered list adds or drops."""
    return norm_code(text.strip().rstrip(","))


def net_lines(added, removed):
    """The added and removed lines that aren't just moved or reformatted within the file."""
    def minus(lines, other):
        left = [norm_line(t) for _, t in other]
        out = []
        for n, t in lines:
            if norm_line(t) in left:
                left.remove(norm_line(t))
            elif t.strip():
                out.append((n, t))
        return out
    return minus(added, removed), minus(removed, added)


def bool_settings(lines):
    out = {}
    for _, text in lines:
        m = BOOL_LINE.match(text)
        if m:
            out[m.group("key").split(".")[-1]] = m.group("val").lower() in TRUE
    return out


def strictness_notes(rel, added, removed):
    now, before = bool_settings(added), bool_settings(removed)
    notes = []
    for key, on in now.items():
        if STRICT_KEY.fullmatch(key) and not on:
            notes.append(f"{rel}: `{key}` desligado")
        elif LOOSE_KEY.fullmatch(key) and on and not before.get(key):
            notes.append(f"{rel}: `{key}` ligado")
    notes += [f"{rel}: `{key}: true` removido" for key, on in before.items()
              if STRICT_KEY.fullmatch(key) and on and key not in now]
    return notes


def ignore_items(lines, text):
    """Items of the ignore/disable lists among lines (numbered in text): a line whose key, parent key
    (less indented, above it) or section is an ignore list."""
    rows = text.splitlines()
    items = set()
    for n, line in lines:
        body = re.sub(r"\s(#|//).*$", "", line)
        own = KEY_LINE.match(body)
        if own and IGNORE_KEY.search(own.group("key").split(".")[-1]):
            items.update(ITEM.findall(body[own.end():]))
            continue
        indent = len(line) - len(line.lstrip())
        context = None
        for prev in reversed(rows[:max(n - 1, 0)]):
            section = SECTION.match(prev)
            if section:
                context = context or section.group("name").split(".")[-1]
                break
            key = KEY_LINE.match(prev)
            if context is None and key and len(prev) - len(prev.lstrip()) < indent:
                context = key.group("key").split(".")[-1]
        if context and IGNORE_KEY.search(context.strip("\"' ")):
            items.update(ITEM.findall(body))
    return items


def file_text(root, rel, rev=None):
    if rev:
        return git(root, "show", f"{rev}:{rel}") or ""
    try:
        with open(os.path.join(root, rel), errors="ignore") as f:
            return f.read(1_000_000)
    except OSError:
        return ""


def limit_value(text):
    value = float(text)
    return float("inf") if value < 0 else value


def limit_text(value):
    return "-1" if value == float("inf") else f"{value:g}"


def config_notes(root, base, diff):
    notes, limits = [], {}
    for rel, (added, removed) in diff.items():
        if is_doc(rel) or re.search(LOCKFILES, rel):
            continue
        added, removed = net_lines(added, removed)
        if TS_CONFIG.search(rel) or LINT_CONFIG.search(rel):
            notes += strictness_notes(rel, added, removed)
        if ESLINT_CONFIG.search(rel):
            was_off = {m.group("rule") for _, t in removed for m in [LINT_OFF.match(t)] if m}
            notes += [f"{rel}: regra `{m.group('rule')}` desligada" for _, t in added
                      for m in [LINT_OFF.match(t)] if m and m.group("rule") not in was_off]
        if LINT_CONFIG.search(rel):
            grown = (ignore_items(added, file_text(root, rel))
                     - ignore_items(removed, file_text(root, rel, base)))
            if grown:
                notes.append(f"{rel}: lista de ignore cresce: " + ", ".join(sorted(grown)[:MAX_LISTED]))
        for label, pattern, only, _ in LIMITS:
            if only and not only.search(rel):
                continue
            for side, lines in (("new", added), ("old", removed)):
                for _, text in lines:
                    for m in pattern.finditer(text):
                        limits.setdefault(label, {"new": [], "old": []})[side].append((limit_value(m.group(1)), rel))
    for label, _, _, higher_is_looser in LIMITS:
        seen = limits.get(label)
        if not seen or not seen["old"]:
            continue
        old, old_rel = (max if higher_is_looser else min)(seen["old"])
        if not seen["new"]:
            notes.append(f"{old_rel}: {label} removido")
            continue
        new, rel = (max if higher_is_looser else min)(seen["new"])
        if (new > old) if higher_is_looser else (new < old):
            notes.append(f"{rel}: {label} " + ("subiu" if higher_is_looser else "baixou")
                         + f" de {limit_text(old)} para {limit_text(new)}")
    return notes


def ruler_notes(root, base):
    """The committed checks.json loosened since the session started, however it was written."""
    old = git(root, "show", f"{base}:{RULER}")
    if old is None:
        return []
    if not os.path.isfile(os.path.join(root, RULER)):
        return [f"{RULER}: apagado"]
    return [f"{RULER}: {note}" for note in ruler_loosening(old, file_text(root, RULER))]


def block_end(lines, i, indent):
    """True if the python block whose last line is lines[i] ends there: the next added line is not
    contiguous, or is a dedent."""
    if i + 1 >= len(lines) or lines[i + 1][0] != lines[i][0] + 1:
        return True
    nxt = lines[i + 1][1]
    return not nxt.strip() or len(nxt) - len(nxt.lstrip()) <= indent


def next_body(lines, i):
    """Index of the line after lines[i] if it is contiguous, else None."""
    if i + 1 < len(lines) and lines[i + 1][0] == lines[i][0] + 1:
        return i + 1
    return None


def only_pass(lines, i, indent):
    """True if the python block opened by lines[i] (`...: pass`, or `...:` and then `pass`) holds only
    `pass` and ends there."""
    if re.search(r":\s*pass\s*$", lines[i][1]):
        body = i
    elif lines[i][1].rstrip().endswith(":"):
        body = next_body(lines, i)
        if body is None or lines[body][1].strip() != "pass":
            return False
    else:
        return False
    return block_end(lines, body, indent)


def python_stub_notes(rel, lines):
    """New defs whose only body is `pass` and new `except` blocks that only `pass` (a comment counts as
    a reason and silences it; so do @abstractmethod and @overload)."""
    notes = []
    for i, (_, text) in enumerate(lines):
        if "#" in text:
            continue
        d, e = PY_DEF.match(text), PY_EXCEPT.match(text)
        if d and not any(ABSTRACT.search(t) for _, t in lines[max(i - 3, 0):i]):
            j = i  # a signature may span lines: find the one that opens the body
            while j is not None and j - i < 10 and not lines[j][1].rstrip().endswith(":") \
                    and not re.search(r":\s*pass\s*$", lines[j][1]):
                j = next_body(lines, j)
            if j is not None and only_pass(lines, j, len(d.group("ind"))):
                notes.append(f"{rel}: `pass` como corpo único de `{d.group('name')}`")
        elif e and only_pass(lines, i, len(e.group("ind"))):
            notes.append(f"{rel}: except vazio `{text.strip()[:60]}`")
    return notes


def stub_notes(changes):
    """Stubs and empty catches in the added lines of non-test code files, untracked files included."""
    root, diff, checks = changes.root, changes.diff(), changes.checks
    sources = {rel: added for rel, (added, _) in diff.items()}
    for rel in changes.untracked[:500]:
        try:
            if os.path.getsize(os.path.join(root, rel)) > BIG_FILE_BYTES:
                continue
        except OSError:
            continue
        text = file_text(root, rel)
        sources[rel] = list(enumerate(text.splitlines(), 1))
    notes = []
    for rel, lines in sorted(sources.items()):
        if not lines or is_doc(rel) or is_test(rel, checks) or DATA_FILE.search(rel) or re.search(LOCKFILES, rel):
            continue
        moved = {norm_line(t) for _, t in diff.get(rel, ([], []))[1]}
        for i, (_, text) in enumerate(lines):
            if norm_line(text) in moved:
                continue
            if STUB.search(text):
                if any(ABSTRACT.search(t) for _, t in lines[max(i - 3, 0):i]):
                    continue
                notes.append(f"{rel}: stub `{text.strip()[:60]}`")
            elif EMPTY_CATCH.search(text):
                notes.append(f"{rel}: catch vazio `{text.strip()[:60]}`")
            elif OPEN_CATCH.search(text):
                j = next_body(lines, i)
                if j is not None and lines[j][1].strip().startswith("}"):
                    notes.append(f"{rel}: catch vazio `{text.strip()[:60]}`")
        if rel.endswith(".py"):
            notes += python_stub_notes(rel, lines)
    return notes


def quality_notice(changes, state, ctx):
    """The new findings as one block for the user ('' when there's none). Each finding is told once."""
    root, base = changes.root, changes.base
    if not base:
        return ""
    notes = list(dict.fromkeys(ruler_notes(root, base) + config_notes(root, base, changes.diff()) + stub_notes(changes)))
    shown = state.get("quality_shown", [])
    fresh = [n for n in notes if hashlib.sha256(n.encode()).hexdigest()[:16] not in shown]
    if not fresh:
        return ""
    state["quality_shown"] = (shown + [hashlib.sha256(n.encode()).hexdigest()[:16] for n in fresh])[-500:]
    for note in fresh:
        ctx.log("stop:quality", note)
    return ("qualidade afrouxada ou código incompleto nesta sessão (confira se foi de propósito):\n- "
            + "\n- ".join(fresh[:15]))


def concerns(check, files):
    """Whether a check with "paths" (glob patterns; `*` crosses folders, so `game/**` and `*.py` match at any
    depth) has a changed file to look at. A check without "paths" always runs."""
    patterns = check.get("paths")
    if not isinstance(patterns, list) or not patterns:
        return True
    return any(fnmatch.fnmatchcase(f, str(p)) for f in files for p in patterns)


def failure_sig(name, out):
    """Same check failing the same way, whatever the run: the failure lines without run-to-run noise."""
    lines = [l.strip() for l in (out or "").splitlines() if FAILURE_LINE.search(l)]
    lines = lines or [l.strip() for l in (out or "").splitlines() if l.strip()]
    norm = set()
    for line in lines:
        for pattern, placeholder in FAILURE_NOISE:
            line = pattern.sub(placeholder, line)
        norm.add(line)
    return hashlib.sha256((name + "\n" + "\n".join(sorted(norm))).encode()).hexdigest()[:16]


def stop(event, ctx):
    root = ctx.root
    path = state_path(root, event.session_id)
    if not path:
        return Decision()
    state = load_state(path)
    base = state.get("start_head") or git(root, "rev-parse", "HEAD")
    checks = load_checks(root)
    changes = SessionChanges(root, base, checks)
    changed = changes.files()
    files = [f for f in changed if not is_doc(f)]
    if not files:
        # Docs only, but the ruler (docs/agents/checks.json) is a doc too.
        notice = quality_notice(changes, state, ctx) if changed else ""
        if notice:
            save_state(path, state)
            return Decision(message="[Okeanos] " + notice)
        return Decision()
    fp = changes.fingerprint()
    if fp in (state.get("passed_fp"), state.get("escalated_fp")):
        return Decision()

    failures, names, sigs, missing = [], [], [], 0
    for check in checks.get("onDone", []):
        cmd = check.get("cmd", "")
        if not cmd or not concerns(check, changed):
            continue
        code, out = run(cmd, root, timeout=int(check.get("timeout", 600)), shell=True)
        if code != 0:
            name = check.get("name", "check")
            failures.append(f"[{name}] `{cmd}` falhou:\n{tail(out)}")
            names.append(name)
            sigs.append(failure_sig(name, out))
            missing += code in (127, 9009) or bool(COMMAND_MISSING.search(out or ""))

    def escalate(kind, why):
        """Stop now, the failure in front of the user: another block would only burn a turn."""
        ctx.log(kind, failures[0].splitlines()[0])
        state["blocks"] = 0
        state["escalated_fp"] = fp
        state["told_failures"] = sorted(set(state.get("told_failures", [])) | set(sigs))
        notice = quality_notice(changes, state, ctx)
        save_state(path, state)
        return Decision(message=f"[Okeanos] {why}:\n\n" + "\n\n".join(failures) + ("\n\n" + notice if notice else ""))

    if failures and any(mark in event.last_message for mark in HANDOFF_MARKS):
        return escalate("stop:handoff", "o agente parou com a definição de pronto falhando porque a correção "
                                        "depende de uma decisão sua")
    if failures and missing == len(failures):
        return escalate("stop:escalate", "a definição de pronto não roda neste ambiente (comando não encontrado). "
                                         "Ajuste o ambiente ou o docs/agents/checks.json")
    if failures and all(s in state.get("told_failures", []) for s in sigs):
        # The user already has this failure (game open, service down, a decision pending): blocking every
        # later turn over it only burns time. A new failure in the same check has another signature.
        ctx.log("stop:known", failures[0].splitlines()[0])
        state["blocks"] = 0
        state["escalated_fp"] = fp
        notice = quality_notice(changes, state, ctx)
        save_state(path, state)
        return Decision(message="[Okeanos] a definição de pronto continua falhando como antes, numa falha que "
                                f"você já recebeu nesta sessão: {', '.join(names)}." + ("\n\n" + notice if notice else ""))
    if failures and state.get("failed_fp") == fp:
        return escalate("stop:escalate", "a definição de pronto continua falhando e nada mudou desde a última "
                                         "tentativa: precisa de você")

    if failures:
        state["blocks"] = state.get("blocks", 0) + 1
        state["failed_fp"] = fp
        ctx.log("stop:block", failures[0].splitlines()[0])
        if state["blocks"] > MAX_BLOCKS:
            return escalate("stop:escalate", f"a definição de pronto falhou {MAX_BLOCKS} vezes seguidas e precisa de você")
        save_state(path, state)
        return Decision(BLOCK, "[Okeanos] definição de pronto: corrija antes de encerrar "
                               f"(tentativa {state['blocks']}/{MAX_BLOCKS}). Se a correção depende de uma decisão do usuário "
                               f"(por exemplo, mudar um teste commitado ou uma regra de produto), não force: explique a decisão "
                               f"e termine sua resposta com a linha `{HANDOFF_MARK}`.\n\n"
                               + "\n\n".join(failures))

    state["blocks"] = 0
    warnings = []
    tamper = tamper_report(changes)
    suppressions = suppression_report(changes)
    size = changed_lines(changes)
    limit = int(checks.get("maxChangedLines", DEFAULT_MAX_LINES))
    # Told once per band of 100 lines, when the turn ends: repeating it every turn only buries it.
    oversized = size > limit and state.get("size_logged") != size // 100
    review = tamper + suppressions
    review_sig = hashlib.sha256("\n".join(review).encode()).hexdigest() if review else ""
    if review and state.get("tamper_sig") != review_sig:
        state["tamper_sig"] = review_sig
        save_state(path, state)
        for note in review:
            ctx.log("stop:tamper" if note in tamper else "stop:suppression", note)
        return Decision(BLOCK, "[Okeanos] pontos que o usuário precisa saber nesta sessão:\n- " + "\n- ".join(review)
                               + "\nNa sua resposta, diga cada um ao usuário com o motivo. Teste afrouxado ou supressão sem motivo forte: desfaça.")
    if state.get("passed_fp") != fp:
        ctx.log("stop:pass", f"{size} linhas")
    state["passed_fp"] = fp
    if oversized:
        warnings.append(f"{size} linhas alteradas nesta sessão (limite {limit}): considere dividir em tickets menores.")
        state["size_logged"] = size // 100
        ctx.log("stop:size", size)
    big = changes.big()
    big_sig = hashlib.sha256("\n".join(big).encode()).hexdigest()[:16] if big else ""
    if big and state.get("big_told") != big_sig:
        listed = ", ".join(big[:MAX_LISTED]) + (f" (+{len(big) - MAX_LISTED})" if len(big) > MAX_LISTED else "")
        warnings.append(f"arquivos com mais de {BIG_FILE_BYTES // 1_000_000} MB ficaram fora da contagem de linhas "
                        f"e da análise linha a linha (gerados?): {listed}")
        state["big_told"] = big_sig
    notice = quality_notice(changes, state, ctx)
    save_state(path, state)
    if tamper:
        warnings.append("testes alterados: " + "; ".join(tamper))
    if suppressions:
        warnings.append(f"{len(suppressions)} supressão(ões) de lint/tipo nova(s)")
    if notice:
        warnings.append(notice)
    if warnings:
        return Decision(message="[Okeanos] " + "\n".join(warnings))
    return Decision()


# ---------------------------------------------------------------------------
# prompt: first message of a session gets the route reminder
# ---------------------------------------------------------------------------

ROUTE_REMINDER = ("[Okeanos] antes de agir nesta demanda, classifique a rota e anuncie em uma linha "
                  "([Okeanos] rota: <Direto|Bug|Feature|Feature grande|Épico|Triagem> · <motivo>). "
                  "Perguntas puras dispensam o anúncio.")


def prompt(event, ctx):
    path = state_path(ctx.root, event.session_id)
    if not path:
        return Decision()
    state = load_state(path)
    if state.get("route_reminded"):
        return Decision()
    state["route_reminded"] = True
    save_state(path, state)
    return Decision(context=ROUTE_REMINDER)
