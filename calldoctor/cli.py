"""Command line.

  calldoctor analyze <call folder> [<call folder> ...] [--agent-prompt FILE]
  calldoctor serve [--port 8000]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(prog="calldoctor")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyze", help="analyse one or more call folders")
    a.add_argument("folders", nargs="+")
    a.add_argument("--agent-prompt", help="the agent's prompt/script, so fixes quote real lines")

    s = sub.add_parser("serve", help="open the dashboard")
    s.add_argument("--port", type=int, default=8000)

    args = p.parse_args(argv)
    if args.cmd == "analyze":
        from .pipeline import analyze_folder

        prompt = Path(args.agent_prompt).read_text(encoding="utf-8") if args.agent_prompt else None
        failed = 0
        for f in args.folders:
            try:
                analyze_folder(f, prompt)
            except Exception as e:          # keep going through a batch; report at the end
                failed += 1
                print(f"[{f}] FAILED: {type(e).__name__}: {e}", file=sys.stderr)
        return 1 if failed else 0

    if args.cmd == "serve":
        import uvicorn

        from . import leads, openplaces, scraper
        leads.clear_stale()
        leads.remove_duplicates()
        openplaces.fill_sure()
        scraper.clear_stale()

        uvicorn.run("calldoctor.web:app", host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
