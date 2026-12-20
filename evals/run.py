"""Run the scripted conversations in `evals/scenarios`.

    uv run python evals/run.py --offline   # CI: the call flow against scripted agent turns
    uv run python evals/run.py --live      # by hand: the real model through Azure Voice Live

Offline runs need Docker (a throwaway Testcontainers Postgres) unless EVALS_DATABASE_URL
names a database to use instead; every clinic table in it is emptied, so never point it at
one whose data matters (the app's own DATABASE_URL is refused). Live runs also read the
app's settings (environment or `.env`), make paid Voice Live calls, and write
`evals/results/YYYY-MM-DD.md`. See evals/README.md.
"""

import argparse
import io
import logging
import os
import sys
from collections.abc import Sequence
from datetime import datetime
from functools import partial
from pathlib import Path

EVALS = Path(__file__).resolve().parent
# The offline run reuses the test suite's fakes (`fakes.fake_voice_session`, `fakes.fake_clock`).
sys.path.insert(0, str(EVALS.parent / "tests"))

import anyio  # noqa: E402

from harness.caller import caller_from_env  # noqa: E402
from harness.database import UnsafeDatabase, eval_engine  # noqa: E402
from harness.live import LiveRow, render_results, results_path, run_live  # noqa: E402
from harness.offline import run_offline  # noqa: E402
from harness.scenario import SCENARIO_DIR, Scenario, load_scenarios  # noqa: E402
from receptionist.clinic import CLINIC_TZ  # noqa: E402
from receptionist.config import load_settings  # noqa: E402

RESULTS_DIR = EVALS / "results"


async def offline(scenarios: Sequence[Scenario], database_url: str | None) -> int:
    failed = 0
    with eval_engine(database_url) as engine:
        for scenario in scenarios:
            result = await run_offline(scenario, engine)
            print(f"{'PASS' if result.passed else 'FAIL'}  {scenario.name}")
            for failure in result.failures:
                print(f"      {failure}")
            failed += not result.passed
    print(f"{len(scenarios) - failed} of {len(scenarios)} scenarios passed offline")
    return 1 if failed else 0


async def live(
    scenarios: Sequence[Scenario],
    database_url: str | None,
    results: Path,
    *,
    transcripts: bool = False,
) -> int:
    settings = load_settings()
    caller = caller_from_env()
    rows: list[LiveRow] = []
    try:
        with eval_engine(database_url) as engine:
            for scenario in scenarios:
                row = await run_live(scenario, engine, settings, caller=caller)
                label = "SKIP" if row.skipped else "PASS" if row.passed else "FAIL"
                print(f"{label}  {scenario.name}")
                for note in row.failures or ([row.skipped] if row.skipped else []):
                    print(f"      {note}")
                if transcripts:
                    print("\n".join(f"      | {line}" for line in row.conversation))
                rows.append(row)
    finally:
        # Paid calls were made: keep what they found, even if the run stopped part way.
        if rows:
            run_date = datetime.now(CLINIC_TZ).date()
            path = results_path(results, run_date)
            path.parent.mkdir(parents=True, exist_ok=True)
            text = render_results(
                run_date,
                settings.voice_live_model,
                rows,
                caller_model=caller.model if caller else None,
            )
            path.write_text(text, encoding="utf-8")
            print(f"Results written to {path}")
    return 0 if len(rows) == len(scenarios) and all(row.passed for row in rows) else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="evals/run.py", description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--offline", action="store_true", help="scripted agent turns (CI)")
    mode.add_argument("--live", action="store_true", help="the real model (paid, by hand)")
    parser.add_argument("--scenario", action="append", help="run only this scenario (repeat)")
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR, help=argparse.SUPPRESS)
    parser.add_argument("--verbose", action="store_true", help="show the app's log lines")
    parser.add_argument("--transcripts", action="store_true", help="print each live conversation")
    args = parser.parse_args(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")  # a model writes curly quotes; Windows may not
    logging.basicConfig(level=logging.INFO if args.verbose else logging.CRITICAL)
    scenarios = load_scenarios(SCENARIO_DIR, names=args.scenario)
    database_url = os.environ.get("EVALS_DATABASE_URL") or None
    try:
        if args.offline:
            return anyio.run(offline, scenarios, database_url)
        return anyio.run(
            partial(live, transcripts=args.transcripts), scenarios, database_url, args.results_dir
        )
    except UnsafeDatabase as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
