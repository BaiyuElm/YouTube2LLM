import argparse
import json
import sys
from pathlib import Path

from . import media, youtube


def cli():
    cmd = argparse.ArgumentParser(prog="yt2llm")
    choices = cmd.add_subparsers(dest="cmd", required=True)
    for name in ("info", "details", "comments", "search", "feed", "channel-info", "captions"):
        sub = choices.add_parser(name)
        sub.add_argument("value")
        if name == "captions":
            sub.add_argument("--track", default="")
            sub.add_argument("--start", type=float, default=0)
            sub.add_argument("--seconds", type=float, default=60)
            sub.add_argument("--keyword", default="")
        if name == "feed":
            sub.add_argument("--limit", type=int, default=10)
        if name in ("search", "comments"):
            sub.add_argument("--limit", type=int, default=10)
            sub.add_argument("--page", default="")
    for name in ("demo", "check", "transcript", "upload-private"):
        sub = choices.add_parser(name)
        sub.add_argument("folder", type=Path)
        if name == "transcript":
            sub.add_argument("language")
            sub.add_argument("--start", type=float, default=0)
            sub.add_argument("--seconds", type=float, default=60)
            sub.add_argument("--keyword", default="")
        if name == "upload-private":
            sub.add_argument("--channel", required=True)
            sub.add_argument("--confirm", required=True, help="full fingerprint printed by check")
    serve = choices.add_parser("serve")
    serve.add_argument("--root", type=Path, required=True)
    serve.add_argument("--progress-dir", type=Path)
    choices.add_parser("login").add_argument("client", type=Path)
    choices.add_parser("channel")
    args = cmd.parse_args()
    name = args.cmd
    if name == "channel-info":
        return youtube.public("channel", args.value)
    if name == "captions":
        return youtube.captions(args.value, args.track, args.start, args.seconds, args.keyword)
    if name == "feed":
        return youtube.feed(args.value, args.limit)
    if name == "info":
        return youtube.lookup(args.value)
    if name in ("search", "comments", "details"):
        return youtube.public(name, args.value, getattr(args, "limit", 10), getattr(args, "page", ""))
    if name == "demo":
        from .demo import demo
        return demo(args.folder)
    if name == "serve":
        from .server import server
        if not args.root.is_dir():
            raise ValueError("请指定已存在的本地素材目录")
        return server(args.root.resolve(), args.progress_dir).run(transport="stdio")
    if name == "check":
        return media.check(args.folder)[0]
    if name == "transcript":
        return media.window(args.folder, args.language, args.start, args.seconds, args.keyword)
    from .upload import run
    return run(name, args)


def main():
    try:
        result = cli()
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, OSError, KeyError, TypeError, ImportError, ArithmeticError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        # Do not print transport/OAuth exception bodies, headers or session URLs.
        print(json.dumps({"error": type(exc).__name__}), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
