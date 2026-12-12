"""One Antigravity CLI conversation turn with explicit, verified continuation."""
import argparse
import json
import math
import os
from pathlib import Path
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_run import (Provider, RunError, lock, main, nonempty, process, read_record,
                        save, unique_fields, valid_thread)


def local_agy():
    # Never search the worker's project for the executable.
    search = [os.environ.get("COMM_AGY_PATH", ""), os.environ.get("PATH", os.defpath),
              str(Path.home() / ".local/bin")]
    paths = [p for entries in search for p in entries.split(os.pathsep) if os.path.isabs(p)]
    return shutil.which("agy", path=os.pathsep.join(paths))


def finite_number(text):
    number = float(text)
    if not math.isfinite(number):
        raise RunError("non-finite number in Antigravity output")
    return number


def completed_turn(stream, workspace, model, parent):
    """Require one init and terminal result, including on a provider resume."""
    session = found_model = answer = None
    for line in stream:
        if not line.strip():
            continue
        row = json.loads(line, object_pairs_hook=unique_fields,
                         parse_constant=finite_number, parse_float=finite_number)
        if not isinstance(row, dict) or answer is not None:
            raise RunError("unexpected Antigravity output")
        kind = row.get("event")
        # A tagged event has exactly one payload. A tool step may report a
        # failed action inside an otherwise successful conversation turn.
        if (kind not in ("init", "step_update", "result")
                or {"init", "step_update", "result"}.intersection(row) != {kind}
                or row.get("error") is not None
                or ("status" in row and (kind != "result" or row["status"] != "SUCCESS"))):
            raise RunError("contradictory Antigravity event")
        if session is None:
            session = row.get("conversation_id")
            info = row.get("init")
            if (kind != "init" or not valid_thread(session) or not isinstance(info, dict)
                    or info.get("error") is not None or info.get("conversation_id", session) != session
                    or (parent and session != parent["conversation_id"])):
                raise RunError("missing or different Antigravity conversation")
            cwd = info.get("cwd")
            if (not nonempty(cwd) or not os.path.isabs(cwd)
                    or str(Path(cwd).resolve(strict=True)) != workspace):
                raise RunError("different Antigravity workspace")
            found_model = info.get("model")
            if not nonempty(found_model) or (model and found_model != model):
                raise RunError("missing or different Antigravity model")
            if info.get("permission_mode") != "request-review":
                raise RunError("Antigravity did not report review mode")
            continue
        if kind not in ("step_update", "result"):
            raise RunError("unexpected Antigravity event")
        data = row.get(kind)
        if (not isinstance(data, dict) or data.get("conversation_id") != session
                or row.get("conversation_id", session) != session):
            raise RunError("event from a different Antigravity conversation")
        if kind == "result":
            n = data.get("num_turns")
            if (data.get("status") != "SUCCESS" or data.get("error") is not None
                    or not nonempty(data.get("response"))
                    or type(n) is not int or n != (parent["num_turns"] + 1 if parent else 1)):
                raise RunError("no successful Antigravity turn")
            answer = dict(conversation_id=session, num_turns=n,
                          model=found_model, reply=data["response"])
    if answer is None:
        raise RunError("no completed Antigravity answer")
    return answer


def model_id(value):
    if not nonempty(value) or value.startswith("-") or any(c.isspace() for c in value):
        raise argparse.ArgumentTypeError("use a model ID from agy models")
    return value


class Antigravity(Provider):
    key = "agy"
    title = "Antigravity"
    session_key = "conversation_id"
    metadata = {"num_turns", "model"}

    def configure(self, parser):
        parser.add_argument("--model", type=model_id)
        parser.add_argument("--effort", choices=["none", "low", "medium", "high", "xhigh", "max"])

    def options(self, args):
        return (["--model", args.model] if args.model else []) + (
            ["--effort", args.effort] if args.effort else [])

    def valid_metadata(self, record):
        return (type(record["num_turns"]) is int and record["num_turns"] >= 1
                and nonempty(record["model"]))

    def invoke(self, root, workspace, message, args, parent):
        # The shared runner holds this conversation's lock for a resume.
        # Treat a prior request as one specific predecessor, not a loose
        # pointer to whichever turn happened most recently.
        if parent:
            head = root / ("thread." + parent["conversation_id"] + ".head")
            previous = read_record(head)
            if (not previous or type(previous.get("num_turns")) is not int
                    or previous != {k: parent[k] for k in ("request_id", "num_turns", "conversation_id")}):
                raise RunError("resume requires the latest local Antigravity request for this conversation")
        binary = local_agy()
        if not binary:
            raise RunError("agy is unavailable on PATH")
        cmd = [binary, "--mode", "plan", "--sandbox", "--disable-slash-commands",
               "--input-format", "stream-json", "--output-format", "stream-json",
               *self.options(args)]
        if parent:
            cmd.extend(["--conversation", parent["conversation_id"]])
        # The empty flag selects print mode. Send one complete user message
        # through stdin, never a prompt argument or a second stream turn.
        cmd.append("--print=")
        task = json.dumps({"event": "user", "message": {
            "role": "user", "content": message.decode("utf-8")}}).encode("ascii") + b"\n"
        response = process(cmd, workspace, task, args.timeout, "agy",
                           lambda events: completed_turn(events, workspace, args.model, parent))
        session = response["conversation_id"]
        marker = dict(request_id=args.request_id, conversation_id=session, num_turns=response["num_turns"])
        # Advance before publishing the reply. On interruption an unavailable
        # head blocks a second continuation from the same predecessor.
        if parent:
            save(head, marker)
        else:
            head = root / ("thread." + session + ".head")
            with lock(head.with_suffix(".lock")) as acquired:
                if not acquired or read_record(head) is not None:
                    raise RunError("Antigravity reused a known conversation")
                save(head, marker)
        return response


if __name__ == "__main__":
    sys.exit(main(Antigravity()))
