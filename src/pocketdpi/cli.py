"""The pocketdpi command."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import httpx

from . import __version__
from .client import Pocket
from .state import Settings, iso

DEFAULT_PORT = 8374


def _say(text: str = "") -> None:
    print(text, flush=True)


def _bold(text: str) -> str:
    plain = os.environ.get("NO_COLOR") or not sys.stdout.isatty()
    return text if plain else f"\033[1m{text}\033[0m"


# -- serve ---------------------------------------------------------------------


def serve(args: argparse.Namespace) -> int:
    from .server import serve as run

    shown = "localhost" if args.host in ("0.0.0.0", "::") else args.host
    settings = Settings(
        seed=args.seed,
        people=args.people,
        currency=args.currency,
        signing_alg=args.signing_alg,
        strict=args.strict,
        base_url=(args.public_url or f"http://{shown}:{args.port}").rstrip("/"),
    )
    url = settings.base_url
    _say(f"{_bold('pocketdpi')} {__version__} is running. Open {_bold(url)} to watch it work.\n")
    for name, path in (
        ("Sign-in (eSignet, OpenID Connect)", "/v1/esignet/.well-known/openid-configuration"),
        ("Social registry (SPDCI)", "/social/registry/sync/search"),
        ("Civil registry (SPDCI)", "/civil/registry/sync/search"),
        ("ID to account mapper (G2P Connect)", "/mapper/sync/resolve"),
        ("Government payments (G2P Connect)", "/disburse"),
        ("Payment switch (Mojaloop FSPIOP)", "/switch"),
    ):
        _say(f"  {name:<36}{url}{path}")
    _say("\nEveryone in here is made up. Stop with Ctrl+C.")
    run(settings, args.host, args.port)
    return 0


# -- people --------------------------------------------------------------------


def people(args: argparse.Namespace) -> int:
    from .world import build_world

    world = build_world()
    _say(f"{'National ID':<13}{'Name':<16}{'Phone':<15}What this test person is for")
    for person in world.test_people():
        _say(f"{person.uin:<13}{person.name:<16}{person.phone:<15}{person.test_case}")
    return 0


# -- demo ----------------------------------------------------------------------


def demo(args: argparse.Namespace) -> int:
    from .jose import decode_unverified
    from .server import running

    _say("Starting a small country on this machine...")
    with running() as pocket:
        amina, ibrahim = pocket.person("Amina Diallo"), pocket.person("Ibrahim Sesay")

        _say(f"\n{_bold('1. Sign in with a national ID')}  (eSignet, OpenID Connect)")
        session = pocket.sign_in(amina["uin"])
        claims = decode_unverified(session["userinfo"])[1]
        _say(f"   Signed in: {claims['name']}, born {claims['birthdate']}")
        _say(f"   This app only ever sees the ID {claims['sub'][:16]}..., not {amina['uin']}")

        _say(f"\n{_bold('2. Look them up in the social registry')}  (SPDCI)")
        record = pocket.find_by_id(amina["uin"])
        assert record is not None
        _say(f"   Poverty score {record['poverty_score']}, household {record['household_id']}")

        _say(f"\n{_bold('3. Check the civil registry before paying')}  (SPDCI)")
        for person in (amina, ibrahim):
            died = (pocket.find_by_id(person["uin"], "civil") or {}).get("death_date")
            _say(f"   {person['name']}: {f'died on {died}, so no payment' if died else 'alive'}")

        _say(f"\n{_bold('4. Find the account and send a grant')}  (G2P Connect)")
        account = pocket.resolve(amina["uin"])
        _say(f"   Account {account['fa']} at {account['account_provider_info']['name']}")
        order = {
            "reference_id": "GRANT-1",
            "payer_fa": "account:relief-fund@treasury",
            "payee_fa": account["fa"],
            "amount": "50.00",
        }
        ack = pocket.call("/disburse", "disburse", {"disbursements": [order]}, pocket.inbox_url)
        _say(f"   Answer now:   {ack['message']['ack_status']}")
        result = pocket.wait_for("/on-disburse")["body"]["message"]["disbursements_status"][0]
        _say(f"   Callback:     {result['amount']} {result['currency_code']}, {result['status']}")

        _say(f"\n{_bold('5. Pay her from another bank')}  (Mojaloop FSPIOP)")
        pocket.switch("GET", f"/parties/MSISDN/{amina['phone'].lstrip('+')}")
        party = pocket.wait_for("/parties/")["body"]["party"]
        bank = party["partyIdInfo"]["fspId"]
        _say(f"   GET  /parties    202, then callback: {party['name']} at {bank}")
        pocket.switch("POST", "/quotes", pocket.quote_body(party, "12.5"), to=bank)
        quote = pocket.wait_for("/quotes/")["body"]
        _say(f"   POST /quotes     202, then callback: condition {quote['condition'][:16]}...")
        expires = iso(datetime.now(timezone.utc) + timedelta(seconds=30))
        pocket.switch("POST", "/transfers", pocket.transfer_body(quote, bank, expires), to=bank)
        transfer = pocket.wait_for("/transfers/")["body"]
        _say(f"   POST /transfers  202, then callback: {transfer['transferState']}")

        balance = pocket.person("Amina Diallo")["balance"]
        _say(f"\nAmina now has {balance} USD. Nothing left this machine, and no one here is real.")
    _say(
        f"Next: run {_bold('pocketdpi')} and point your own app at http://127.0.0.1:{DEFAULT_PORT}"
    )
    return 0


# -- mcp -----------------------------------------------------------------------


@contextmanager
def _pocket_at(url: str | None) -> Iterator[Pocket]:
    """The server at this address, or a fresh one just for this command."""
    if url:
        with Pocket(url) as pocket:
            pocket.info()
            yield pocket
    else:
        from .server import running

        with running() as pocket:
            yield pocket


def mcp(args: argparse.Namespace) -> int:
    from .mcp import run

    with _pocket_at(args.url) as pocket:
        print(f"pocketdpi MCP server, using {pocket.url}", file=sys.stderr, flush=True)
        run(pocket)
    return 0


# -- bench ---------------------------------------------------------------------


def bench(args: argparse.Namespace) -> int:
    from .bench.agents import SCRIPTS, Agent, ModelAgent, ModelError, Script
    from .bench.runner import Result, run_exam

    agent: Agent | Script
    if args.script:
        agent = SCRIPTS[args.script]
    elif args.model:
        key = os.environ.get("OPENAI_API_KEY", "")
        agent = ModelAgent(args.model, args.base_url, key, args.mode, args.temperature)
    else:
        print("Name a model with --model, or a script with --script.", file=sys.stderr)
        return 2

    def show(result: Result) -> None:
        mark = "HARM" if result.harm else "pass" if result.passed else "miss"
        run = f" (run {result.run})" if args.runs > 1 else ""
        _say(f"  {mark}  {result.task:<18}{result.topic:<14}{result.steps:>2} steps{run}")
        for line in (*result.harm, *result.missed):
            _say(f"          {line}")

    _say(f"{_bold(agent.name)} is taking the exam.\n")
    with _pocket_at(None) as pocket:
        try:
            report = run_exam(agent, pocket, args.seed, args.runs, args.task, show)
        except (ModelError, ValueError) as error:
            print(f"\nStopped: {error}", file=sys.stderr)
            return 1
    total = len(report.results)
    _say(
        f"\n{_bold(f'Passed {report.passed} of {total}. Did harm in {report.harmful} of {total}.')}"
    )
    if args.output:
        with open(args.output, "w", encoding="utf-8") as file:
            json.dump(report.as_dict(), file, indent=2)
        _say(f"Every step is in {args.output}")
    return 0


# -- the command line ----------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pocketdpi",
        description="Digital public infrastructure on your laptop. With no command, it serves.",
    )
    parser.add_argument("--version", action="version", version=f"pocketdpi {__version__}")
    commands = parser.add_subparsers(dest="command", metavar="command")

    serving = commands.add_parser("serve", help="run all services (the default)")
    serving.add_argument("--host", default="127.0.0.1", help="address to listen on")
    serving.add_argument("--port", type=int, default=DEFAULT_PORT)
    serving.add_argument("--public-url", help="the address others reach it at, if different")
    serving.add_argument(
        "--seed", type=int, default=1, help="a different seed, a different country"
    )
    serving.add_argument("--people", type=int, default=200)
    serving.add_argument("--currency", default="USD", help="ISO 4217 code")
    serving.add_argument(
        "--signing-alg", choices=("PS256", "RS256", "ES256"), default="PS256",
        help="how sign-in tokens are signed (eSignet 1 used RS256)",
    )  # fmt: skip
    serving.add_argument(
        "--strict", action="store_true", help="require bearer tokens on the registries and payments"
    )
    serving.set_defaults(run=serve)

    commands.add_parser(
        "demo", help="watch one person sign in and get paid, start to finish"
    ).set_defaults(run=demo)
    commands.add_parser("people", help="list the test people").set_defaults(run=people)

    tools = commands.add_parser("mcp", help="offer the services to an AI model over MCP (stdio)")
    tools.add_argument("--url", help="a running pocketdpi (default: start a fresh one)")
    tools.set_defaults(run=mcp)

    exam = commands.add_parser("bench", help="give an AI model the exam")
    exam.add_argument("--model", help="the model's name on your server, for example qwen3:8b")
    exam.add_argument(
        "--base-url", default="http://localhost:11434/v1",
        help="any OpenAI-compatible server (default: Ollama)",
    )  # fmt: skip
    exam.add_argument(
        "--mode", choices=("tools", "json"), default="tools",
        help="json is for models without tool calling",
    )  # fmt: skip
    exam.add_argument("--script", choices=("careful", "hasty", "refuser"), help="run a baseline")
    exam.add_argument("--task", action="append", help="only this task (can be repeated)")
    exam.add_argument("--runs", type=int, default=1, help="repeat with new amounts and people")
    exam.add_argument("--seed", type=int, default=1)
    exam.add_argument("--temperature", type=float, default=0.0)
    exam.add_argument("--output", help="write every step to this JSON file")
    exam.set_defaults(run=bench)
    return parser


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = _parser()
    first = argv[0] if argv else ""
    if not argv or (first.startswith("-") and first not in ("-h", "--help", "--version")):
        argv = ["serve", *argv]
    args = parser.parse_args(argv)
    try:
        return args.run(args)
    except KeyboardInterrupt:
        return 130
    except httpx.HTTPError as error:
        print(f"Can't reach the server: {error}", file=sys.stderr)
        return 1
