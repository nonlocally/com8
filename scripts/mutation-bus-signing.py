#!/usr/bin/env python3
"""Mutation pass over the signing code. Never writes the real sources.

Each mutant is one small change to one function: a comparison turned round,
`and` for `or`, a refusal removed, a constant moved, a branch forced. The
mutated file is written into a temporary copy of the repository's lib/,
scripts/ and spec/, and the signing suites are run there. A mutant is killed
when a suite fails or does not finish; it survives when every suite passes.

    scripts/mutation-bus-signing.py                 # the core, lib/bus_signing.py
    scripts/mutation-bus-signing.py --target hub    # the hub's ingest and registry
    scripts/mutation-bus-signing.py --target client # the client's signing and verification
    scripts/mutation-bus-signing.py --list          # the mutants, without running them

Exit status is 0 only when every mutant is killed or listed in ACCEPTED below
with its reason.
"""
import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import contextlib
import copy
import os
from pathlib import Path
import resource
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
SPEC, UNIT, CLIENT = ("scripts/test-bus-signing-spec.py", "scripts/test-bus-signing.py", "scripts/test-bus-signing-client.py")
# File, the functions in it that are mutated (None: all), and the suites that import it.
TARGETS = {
    "core": ("lib/bus_signing.py", None, (SPEC, UNIT, CLIENT)),
    "hub": ("lib/bus_broker.py", {"_signing_mode", "_active_key", "_key_record", "_key_rotations", "_verify_signed",
                                  "_op_key_enroll", "_op_key_revoke", "_op_key_list", "_op_signing_set"}, (UNIT, CLIENT)),
    "client": ("lib/bus.py", {"agent_key_dir", "agent_key", "enroll_agent_key", "resolve_recipient", "sign_outbound",
                              "signed_request", "inspect_inbound", "key_command"}, (CLIENT,)),
}
SWAPS = {ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
         ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In,
         ast.And: ast.Or, ast.Or: ast.And, ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv,
         ast.FloorDiv: ast.Mult, ast.BitAnd: ast.BitOr, ast.Mod: ast.Mult}

# Survivors that change nothing a caller can observe, each with its reason.
# Keyed by target and by the mutant's description, which names the function
# and the change, not a line number.
ACCEPTED = {
    "core": {
        "_ssh_keygen: 20 -> 21 in `20`":
            "the bound on how long ssh-keygen may take; one second more changes no decision",
    },
    "client": {
        "enroll_agent_key: True -> False in `True`":
            "missing_ok on removing key.pub, which ssh-keygen has always just written",
        "key_command: True -> False in `True` #4":
            "missing_ok on removing key.next.pub, which ssh-keygen has always just written",
        "sign_outbound: condition forced true in `if key is None:`":
            "enrols again a key that is enrolled, which returns the same key without asking the hub",
        "sign_outbound: condition forced true in `if request_id is not None:`":
            "looks up a stored envelope under no request id, and there is never one",
    },
}


def _docstrings(tree):
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                found.add(id(first.value))
    return found


def _sites(tree, functions):
    """(function name, node) for every node that can be mutated."""
    skip = _docstrings(tree)

    def visit(node, owner):
        if isinstance(node, ast.FunctionDef):
            if functions is None:
                owner = node.name if owner == "<module>" else owner
            elif node.name in functions:
                owner = node.name
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets):
            return
        # The wording of an error for a programmer or an operator is not behaviour.
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in ("ValueError", "BusError") and node.args):
            wording = node.args[0]
            if isinstance(wording, ast.BinOp) and isinstance(wording.op, ast.Mod):
                skip.add(id(wording))       # a formatted message: neither the template nor the `%`
                wording = wording.left
            if isinstance(wording, ast.Constant):
                skip.add(id(wording))
        if functions is None or owner in functions:
            if id(node) not in skip:
                yield owner or "<module>", node
        for child in ast.iter_child_nodes(node):
            yield from visit(child, owner)

    yield from visit(tree, "<module>" if functions is None else None)


def _mutations(node):
    """(description, function that mutates a copy of the node in place) pairs."""
    if isinstance(node, ast.Compare):
        for index, op in enumerate(node.ops):
            if type(op) in SWAPS:
                new = SWAPS[type(op)]
                yield "%s -> %s" % (type(op).__name__, new.__name__), lambda n, i=index, new=new: n.ops.__setitem__(i, new())
    elif isinstance(node, ast.BoolOp) and type(node.op) in SWAPS:
        yield "%s -> %s" % (type(node.op).__name__, SWAPS[type(node.op)].__name__), \
            lambda n: setattr(n, "op", SWAPS[type(n.op)]())
    elif isinstance(node, ast.BinOp) and type(node.op) in SWAPS:
        yield "%s -> %s" % (type(node.op).__name__, SWAPS[type(node.op)].__name__), \
            lambda n: setattr(n, "op", SWAPS[type(n.op)]())
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yield "not removed", lambda n: (setattr(n, "op", ast.UAdd()), setattr(n, "operand", ast.Call(
            func=ast.Name(id="bool", ctx=ast.Load()), args=[n.operand], keywords=[])))
    elif isinstance(node, ast.Constant):
        value = node.value
        if value is True or value is False:
            yield "%r -> %r" % (value, not value), lambda n: setattr(n, "value", not n.value)
        elif isinstance(value, int):
            yield "%r -> %r" % (value, value + 1), lambda n: setattr(n, "value", n.value + 1)
        elif isinstance(value, (str, bytes)):
            extra = "X" if isinstance(value, str) else b"X"
            yield "%r -> %r" % (value, value + extra), lambda n, extra=extra: setattr(n, "value", n.value + extra)
    elif isinstance(node, (ast.If, ast.IfExp)):
        yield "condition forced true", lambda n: setattr(n, "test", ast.Constant(value=True))
        yield "condition forced false", lambda n: setattr(n, "test", ast.Constant(value=False))


def _statement_mutations(body):
    """(description, index) for statements that can be dropped from a body."""
    for index, statement in enumerate(body):
        if isinstance(statement, ast.Raise):
            yield "raise removed", index
        elif isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Call):
            yield "call removed", index
        elif (isinstance(statement, ast.Return) and statement.value is not None
              and not (isinstance(statement.value, ast.Constant) and statement.value.value is None)):
            yield "return None", index


def mutants(source, functions):
    """Yield (description, mutated source). Descriptions are unique."""
    tree = ast.parse(source)
    seen = {}

    def emit(owner, node, description, mutated):
        text = ast.unparse(node).splitlines()[0][:70]
        base = "%s: %s in `%s`" % (owner, description, text)
        seen[base] = seen.get(base, 0) + 1
        return (base if seen[base] == 1 else "%s #%d" % (base, seen[base])), ast.unparse(mutated)

    sites = list(_sites(tree, functions))
    index_of = {id(node): position for position, node in enumerate(ast.walk(tree))}
    for owner, node in sites:
        for description, change in _mutations(node):
            clone = copy.deepcopy(tree)
            target = list(ast.walk(clone))[index_of[id(node)]]
            change(target)
            ast.fix_missing_locations(clone)
            yield emit(owner, node, description, clone)
        for field in ("body", "orelse"):
            body = getattr(node, field, None)
            if not isinstance(body, list) or not body or not isinstance(body[0], ast.stmt):
                continue
            for description, position in _statement_mutations(body):
                clone = copy.deepcopy(tree)
                target = list(ast.walk(clone))[index_of[id(node)]]
                statement = getattr(target, field)[position]
                if description == "return None":
                    statement.value = ast.Constant(value=None)
                else:
                    getattr(target, field)[position] = ast.Pass()
                ast.fix_missing_locations(clone)
                yield emit(owner, body[position], description, clone)


TIME_LIMIT = 180
DESCRIPTOR_LIMIT = 512


def _confine():
    resource.setrlimit(resource.RLIMIT_NOFILE, (DESCRIPTOR_LIMIT, DESCRIPTOR_LIMIT))


def run(work, relative, mutated, suites):
    """True when a suite notices the mutant."""
    (work / relative).write_text(mutated)
    environment = {key: value for key, value in os.environ.items() if not key.startswith(("BUS_", "COM8_", "COMM_"))}
    environment.update(PYTHONDONTWRITEBYTECODE="1", TMPDIR=str(work / "tmp"))
    for suite in suites:
        # A mutant may loop, leak descriptors or fork without end. It gets a
        # small descriptor table and a process group of its own, and the whole
        # group is killed when its time is up, so it cannot take the machine's.
        process = subprocess.Popen([sys.executable, "-B", str(work / suite)], cwd=work, env=environment,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True, preexec_fn=_confine)
        try:
            code = process.wait(timeout=TIME_LIMIT)
        except subprocess.TimeoutExpired:
            code = None
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        if code != 0:
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--target", choices=sorted(TARGETS), default="core")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--jobs", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    parser.add_argument("--only", help="run only mutants whose description contains this text")
    args = parser.parse_args()
    relative, functions, suites = TARGETS[args.target]
    source = (ROOT / relative).read_text()
    found = [item for item in mutants(source, functions) if not args.only or args.only in item[0]]
    if args.list:
        for description, _ in found:
            print(description)
        print("%d mutants" % len(found))
        return 0
    with tempfile.TemporaryDirectory(prefix="bus-signing-mutation-") as temp:
        works = []
        for job in range(args.jobs):
            work = Path(temp) / str(job)
            for directory in ("lib", "scripts"):
                shutil.copytree(ROOT / directory, work / directory, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            (work / "spec" / "lean").mkdir(parents=True)
            for name in ("cases.jsonl", "cases.sha256"):
                shutil.copy(ROOT / "spec" / "lean" / name, work / "spec" / "lean" / name)
            (work / "tmp").mkdir()
            works.append(work)
        # The unmutated copy must pass, or a "kill" would mean nothing.
        if run(works[0], relative, source, suites):
            print("the suites fail on the unmutated copy; nothing was measured")
            return 2
        free = list(works)

        def judge(item):
            work = free.pop()
            try:
                return item[0], run(work, relative, item[1], suites)
            finally:
                (work / relative).write_text(source)
                free.append(work)

        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(judge, found))
    accepted = ACCEPTED.get(args.target, {})
    survivors = [description for description, killed in results if not killed]
    unexplained = [description for description in survivors if description not in accepted]
    for description in survivors:
        print("SURVIVED%s: %s" % (" (accepted: %s)" % accepted[description] if description in accepted else "", description))
    killed = len(results) - len(survivors)
    print("%s: %d mutants, %d killed, %d survived (%d accepted with a reason, %d unexplained)"
          % (relative, len(results), killed, len(survivors), len(survivors) - len(unexplained), len(unexplained)))
    return 1 if unexplained else 0


if __name__ == "__main__":
    sys.exit(main())
