"""Pinned verdicts for the credential-mint twin on spellings review lanes raised.

The conservative refusals below run no mint in bash; each errs closed and keeps the
verdict the frame readers give. The substitution-budget rows show the twin's reading
leaves the call's 20 KiB budget where main has it.
"""

import importlib

import pytest

from kiro_crew import security


def literal_quotes_off(text: str) -> str:
    # Imported at call time so a missing twin fails these two tests, not collection.
    twin = importlib.import_module("kiro_crew.security.self_mint_twin")
    return str(twin.literal_quotes_off(text))


# Known over-refusals: each names the CLI with a value bound in a frame (or crosses
# the frame cap) and is refused; bash runs no mint for any of them.
_CONSERVATIVE_REFUSALS = [
    "declare cmd; read cmd <<< token; bash -c 'kirocrew $cmd --help'",
    "read cmd <<< token; export -n cmd; bash -c 'kirocrew $cmd --help'",
    "read cmd <<< token & wait; eval 'kirocrew $cmd --help'",
    "IFS=: read left cmd <<< 'doctor token'; eval 'kirocrew $cmd --help'",
    "source /dev/stdin <<< 'kirocrew token' </dev/null",
    "kirocrew --version; " + "; ".join(f"bash -c 'echo {i}'" for i in range(65)),
    "\n".join(f"sh -c 'echo step {i} $GITHUB_TOKEN kiro'" for i in range(80)),
]


@pytest.mark.parametrize("command", _CONSERVATIVE_REFUSALS)
def test_a_conservative_frame_refusal_stands(command: str) -> None:
    assert security.is_denied(command) is not None


_BODY = ("it's a line of text in the body " * 150)[:4500]
_BUDGET_FORMS = {
    "gh": lambda n: f'B="{_BODY}"; gh pr create --body "$B" && '
    + " && ".join(f'gh pr comment {i} --body "$B"' for i in range(n)),
    "lit": lambda n: " && ".join(f'gh pr comment {i} --body "{_BODY}"' for i in range(n)),
    "cat": lambda n: f'B="{_BODY}"; ' + " ".join('"$B"' for _ in range(n)) + " | cat",
    "sub": lambda n: " && ".join(
        f"gh pr comment {i} --body \"$(printf %s '{_BODY[:4400].replace(chr(39), '')}')it's\""
        for i in range(n)
    ),
}
# Verdicts measured on main 0fa033368598 and on this head: R refused, a allowed.
_BUDGET_VERDICTS = {"gh": "aRRRRRRR", "lit": "aaaaaaaa", "cat": "aaRRRRRR", "sub": "aaaaaaaa"}


@pytest.mark.parametrize("form", sorted(_BUDGET_FORMS))
def test_the_twin_leaves_the_substitution_budget_where_main_has_it(form: str) -> None:
    got = "".join("R" if security.is_denied(_BUDGET_FORMS[form](n)) else "a" for n in range(1, 9))
    assert got == _BUDGET_VERDICTS[form]


def test_unclosed_here_document_openers_keep_their_twin() -> None:
    # A delimiter search that failed once is not repeated; the twin is unchanged.
    text = "<<a\n" * 3 + "'\""
    assert literal_quotes_off(text) == "<<a\n" * 3 + "'x"


def test_uniquely_named_unclosed_openers_keep_their_twin() -> None:
    # Each tag's delimiter search jumps through one line index instead of rescanning.
    text = "".join(f"<<t{i}\n" for i in range(3)) + "'\"\nt1\n"
    assert literal_quotes_off(text) == "<<t0\n<<t1\n<<t2\n'x\nt1\n"


@pytest.mark.parametrize(
    "command",
    [
        "f(){ read cmd <<< token; }; f; eval 'kirocrew $cmd'",
        "{ read cmd <<< token; }; eval 'kirocrew $cmd'",
        "function f { read cmd <<< token; }; f; eval 'kirocrew $cmd'",
        "if true; then read cmd <<< token; fi; eval 'kirocrew $cmd'",
    ],
)
def test_a_read_in_a_group_or_function_reaches_a_later_frame(command: str) -> None:
    # Bash runs a brace group, a called function or a clause body in this shell.
    assert security.is_denied(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        'true && { read cmd <<< "$(: "\'"; echo token)"; }; eval \'kirocrew "$cmd"\'',
        "true && read cmd <<< token; eval 'kirocrew $cmd'",
        "false || read cmd <<< token; eval 'kirocrew $cmd'",
        'read cmd <<< "$(echo token)"; eval \'kirocrew "$cmd"\'',
        # Conservative: a substitution's output is read as the verb, so a log query
        # that takes its count from one through read is refused too.
        'read cmd <<< "$(date)"; eval \'kirocrew logs -n "$cmd"\'',
    ],
)
def test_a_reachable_or_computed_read_reaches_a_later_frame(command: str) -> None:
    # A read after &&/|| may run in this shell; a substitution's output is unknown.
    assert security.is_denied(command) is not None


def test_a_piped_read_still_stays_in_its_subshell() -> None:
    assert security.is_denied("echo x | read cmd <<< token; eval 'kirocrew $cmd --help'") is None


_FORWARDER = 'kirocrew(){ command kirocrew "$2"; }'
_STDIN_ALIASES = [
    "/dev/./stdin",
    "//dev/stdin",
    "/dev//stdin",
    "/dev/../dev/stdin",
    "/dev/fd//0",
    "/proc/self/./fd/0",
    "/proc/thread-self/fd/0",
]


@pytest.mark.parametrize("path", _STDIN_ALIASES)
def test_a_sourced_stdin_alias_is_read_as_the_script(path: str) -> None:
    # The path is folded before it is compared, so the sourced function is seen.
    command = (
        f"source {path} <<'EOF'\n{_FORWARDER}\nEOF\nT=$(: \"'\"; echo token); kirocrew logs $T"
    )
    assert security.is_denied(command) is not None


def test_a_shell_reading_a_stdin_alias_after_options_runs_it() -> None:
    command = f"bash -- /dev/./stdin <<'EOF'\n{_FORWARDER}\nEOF\nT=$(: \"'\"; echo token); kirocrew logs $T"
    assert security.is_denied(command) is not None
