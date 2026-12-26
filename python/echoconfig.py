"""Check, apply or export the stations file from the command line.

    docker exec echoradio python -m echoconfig validate /path/stations.json
    docker exec echoradio python -m echoconfig apply /path/stations.json [--prune]
    docker exec echoradio python -m echoconfig export [/path/stations.json]

``validate`` only reads. ``apply`` writes the stream definitions, restarts liquidsoap (a gap of a
few seconds on every stream) and the web app, and generates missing fallback audio. ``--prune``
also deletes the streams the file does not mention, with their recordings. See docs/stations-file.md.
"""
from __future__ import annotations

import argparse
import json
import os
import sys


def _drop_privileges() -> None:
    """``docker exec`` runs as root; write as the owner of the data directory instead."""
    if os.geteuid() != 0:
        return
    data_root = os.environ.get("DATA_ROOT", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
    try:
        st = os.stat(data_root)
    except OSError:
        return
    if st.st_uid != 0:
        os.setgroups([])
        os.setgid(st.st_gid)
        os.setuid(st.st_uid)
        os.environ.setdefault("HOME", "/home/streamer")


def _read(path: str):
    with (sys.stdin if path == "-" else open(path, encoding="utf-8")) as fh:
        return json.load(fh)


def _report(result) -> None:
    for e in result.errors:
        print(f"error: {e}", file=sys.stderr)
    for w in result.warnings:
        print(f"warning: {w}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m echoconfig", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("validate", help="check a stations file; writes nothing")
    p.add_argument("file", help="stations JSON file, or - for standard input")
    p = sub.add_parser("apply", help="create and update streams from a stations file")
    p.add_argument("file", help="stations JSON file, or - for standard input")
    p.add_argument("--prune", action="store_true",
                   help="also delete streams that are not in the file, with their recordings")
    p = sub.add_parser("export", help="write the current streams as a stations file")
    p.add_argument("file", nargs="?", default="-", help="output file (default: standard output)")
    args = parser.parse_args(argv)

    _drop_privileges()
    from mods import backups, engine, stationsfile, streams, supervisor

    if args.command == "export":
        text = json.dumps(stationsfile.export(), indent=2, ensure_ascii=False) + "\n"
        if args.file == "-":
            sys.stdout.write(text)
        else:
            with open(args.file, "w", encoding="utf-8") as fh:
                fh.write(text)
        return 0

    try:
        doc = _read(args.file)
    except (OSError, ValueError) as exc:
        print(f"error: cannot read {args.file}: {exc}", file=sys.stderr)
        return 2

    if args.command == "validate":
        result = stationsfile.check(doc)
        _report(result)
        if result.ok:
            new = sum(1 for item in result.plan if item["new"])
            print(f"OK: {len(result.plan)} streams ({new} new, {len(result.plan) - new} existing)"
                  + (f"; {len(result.unlisted)} existing streams are not in the file" if result.unlisted else ""))
        return 0 if result.ok else 1

    def log(msg: str) -> None:
        print(msg, flush=True)

    backups.snapshot("before-apply")
    result = stationsfile.apply(doc, log=log, create_server_config=True)
    _report(result)
    if not result.ok:
        return 1
    if args.prune and result.unlisted:
        # Take them out of liquidsoap before their files go (sharing streams first).
        doomed = sorted((m for m in streams.all_streams() if m["stub"] in result.unlisted),
                        key=lambda m: not streams.is_shared(m))
        for meta in doomed:
            streams.update_metadata(meta["stub"], status="STOPPED")
    res = engine.sync(log=log)
    running = res.get("status") == "success"
    if not running:
        log(f"liquidsoap was not restarted ({res.get('message', 'supervisord unreachable')}); "
            "the streams are picked up when the container starts")
    pruned = 0
    if args.prune and result.unlisted:
        # Never delete a recording directory under a recorder that may still be writing to it.
        if not running and engine.process().get("statename") in ("RUNNING", "STARTING"):
            log("liquidsoap is still running the old script: the streams not in the file were switched off "
                "but not deleted; run apply --prune again")
        else:
            for meta in doomed:
                streams.delete_stream_files(meta["stub"])
                log(f"[{meta['stub']}] deleted (not in the file)")
            pruned = len(doomed)
    if running:
        # The web app caches stream definitions and segment indexes.
        supervisor.control("restart", "web")
    for stub in result.stubs:
        meta = streams.load_metadata(stub)
        if meta:
            streams.ensure_fallback_sets(meta, log=log)
    backups.snapshot("apply")
    log(f"Applied: {len(result.stubs)} streams ({len(result.created)} new)"
        + (f", {pruned} deleted" if pruned
           else f"; {len(result.unlisted)} streams not in the file were left alone" if result.unlisted else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
