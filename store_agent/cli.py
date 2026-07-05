"""Interactive command-line front end for the store agent."""

import argparse
import json
import os
import sys

from . import db
from .agent import DEFAULT_MODEL, StoreAgent
from .tools import make_executor

BANNER = """\
Retail Store Agent -- today is %s
Type an instruction ("ring up two blue medium tees for a walk-in"), or:
  /help    show examples      /reset   forget this conversation
  /quit    exit               (state resets to the seed data on restart)
"""

EXAMPLES = """\
Try things like:
  Ring up two Classic Tees, Blue Medium, and one Canvas Tote for a walk-in paying cash.
  Sarah Chen is returning one Navy Large hoodie from order O-1006. It's in good condition.
  Put all hoodies on 20%% off from 2026-06-20 to 2026-06-22.
  Reorder anything below its reorder point from the best supplier.
  What were my top five products by profit margin last month?
  What's about to stock out?
"""


def _supports_color(stream):
    return hasattr(stream, "isatty") and stream.isatty() and os.environ.get("TERM") != "dumb"


class Palette(object):
    def __init__(self, enabled):
        self.dim = "\033[2m" if enabled else ""
        self.bold = "\033[1m" if enabled else ""
        self.cyan = "\033[36m" if enabled else ""
        self.reset = "\033[0m" if enabled else ""


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="store-agent",
        description="An AI agent that runs a small retail store. Talk to it in plain English.",
    )
    parser.add_argument("--model", default=os.environ.get("STORE_AGENT_MODEL", DEFAULT_MODEL),
                        help="Claude model id (default: %(default)s)")
    parser.add_argument("--db", default=None, metavar="PATH",
                        help="Persist store state to a SQLite file (default: fresh in-memory "
                             "store from data/*.csv each session)")
    parser.add_argument("--today", default=db.TODAY,
                        help="The store's 'today' (default: %(default)s, per the assignment)")
    parser.add_argument("--quiet", action="store_true",
                        help="Hide the tool-call trace lines")
    parser.add_argument("-p", "--prompt", action="append", default=None, metavar="TEXT",
                        help="Run one or more instructions non-interactively, then exit "
                             "(repeatable; turns share one session)")
    args = parser.parse_args(argv)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.stderr.write(
            "error: ANTHROPIC_API_KEY is not set.\n"
            "       export ANTHROPIC_API_KEY=sk-ant-...   and run again.\n"
        )
        return 2

    interactive = args.prompt is None and sys.stdin.isatty()
    colors = Palette(_supports_color(sys.stdout))

    conn = db.open_store(args.db)
    executor = make_executor(conn, args.today)

    def on_tool_call(name, tool_args):
        if args.quiet:
            return
        rendered = json.dumps(tool_args, default=str)
        if len(rendered) > 120:
            rendered = rendered[:117] + "..."
        sys.stdout.write("%s  * %s %s%s\n" % (colors.dim, name, rendered, colors.reset))
        sys.stdout.flush()

    def on_text(chunk):
        sys.stdout.write(chunk)
        sys.stdout.flush()

    agent = StoreAgent(
        executor,
        model=args.model,
        today=args.today,
        on_tool_call=on_tool_call,
        on_text=on_text,
    )

    def run_turn(text):
        try:
            agent.send(text)
            sys.stdout.write("\n")
        except KeyboardInterrupt:
            sys.stdout.write("\n%s(interrupted)%s\n" % (colors.dim, colors.reset))
            raise
        except Exception as exc:
            sys.stdout.write("\n[error talking to the model: %s]\n" % exc)
        sys.stdout.flush()

    # ---- non-interactive: -p flags, or piped stdin ----
    if args.prompt is not None:
        for text in args.prompt:
            sys.stdout.write("%s> %s%s\n" % (colors.bold, text, colors.reset))
            run_turn(text)
        return 0
    if not interactive:
        for line in sys.stdin:
            text = line.strip()
            if not text:
                continue
            sys.stdout.write("%s> %s%s\n" % (colors.bold, text, colors.reset))
            run_turn(text)
        return 0

    # ---- interactive REPL ----
    try:
        import readline  # noqa: F401  (line editing + history for free)
    except ImportError:
        pass

    sys.stdout.write(BANNER % args.today)
    while True:
        try:
            text = input("%s>%s " % (colors.cyan, colors.reset)).strip()
        except EOFError:
            sys.stdout.write("\nbye\n")
            return 0
        except KeyboardInterrupt:
            sys.stdout.write("\n(^C again or /quit to exit)\n")
            try:
                text = input("%s>%s " % (colors.cyan, colors.reset)).strip()
            except (EOFError, KeyboardInterrupt):
                sys.stdout.write("\nbye\n")
                return 0
        if not text:
            continue
        if text in ("/quit", "/exit", "quit", "exit"):
            sys.stdout.write("bye\n")
            return 0
        if text == "/help":
            sys.stdout.write(EXAMPLES)
            continue
        if text == "/reset":
            agent.reset()
            sys.stdout.write("(conversation cleared; store state unchanged)\n")
            continue
        try:
            run_turn(text)
        except KeyboardInterrupt:
            continue


if __name__ == "__main__":
    sys.exit(main())
