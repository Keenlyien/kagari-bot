"""Ask AniList for title suggestions and report what happened.

Used in two places:
  * at start-up, so the console says right away whether AniList is reachable and how fast;
  * as a command, `python -m kagari.check frieren`, to see what AniList does from this computer.
"""

import asyncio
import sys
import time
from dataclasses import dataclass, field
from typing import Optional

import aiohttp

from kagari.anilist import AniListClient, AniListError
from kagari.embeds import display_title

SLOW_SECONDS = 2.5  # Discord gives bots 3 seconds to answer an autocomplete


@dataclass
class CheckResult:
    ok: bool
    seconds: float
    titles: list[str] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def slow(self) -> bool:
        return self.seconds >= SLOW_SECONDS

    def summary(self) -> str:
        if not self.ok:
            return f"failed after {self.seconds:.2f}s: {self.error}"
        if not self.titles:
            return f"answered in {self.seconds:.2f}s but found no titles"
        return f"{len(self.titles)} titles in {self.seconds:.2f}s"


async def check_suggestions(client: AniListClient, text: str, clock=time.monotonic) -> CheckResult:
    started = clock()
    try:
        results = await client.autocomplete(text)
    except asyncio.TimeoutError:
        return CheckResult(False, clock() - started, error="the request timed out")
    except AniListError as exc:
        return CheckResult(False, clock() - started, error=f"{type(exc).__name__}: {exc}")
    titles = [display_title(item.get("title")) for item in results if isinstance(item, dict)]
    return CheckResult(True, clock() - started, titles)


async def _run(text: str) -> int:
    print(f"Asking AniList for suggestions for {text!r} (the same request /anime sends)...\n")
    async with aiohttp.ClientSession() as session:
        # A new client each time, so the second try is not answered from the first one's cache
        # but does reuse the open connection, which is what a running bot does.
        first = await check_suggestions(AniListClient(session), text)
        second = await check_suggestions(AniListClient(session), text)

    print(f"  Try 1 (opens a connection): {first.summary()}")
    print(f"  Try 2 (connection reused):  {second.summary()}")
    if first.titles:
        print("\n  Titles AniList suggested:")
        for title in first.titles:
            print(f"    - {title}")

    print()
    if not (first.ok and second.ok):
        print("RESULT: AniList could not be reached or refused the request (see above).")
        print("        Send me these lines. A firewall, VPN, antivirus or AniList being down")
        print("        would all show up here.")
        return 1
    if not first.titles:
        print("RESULT: AniList answered but has no titles for that text.")
        return 1
    if first.slow:
        print(f"RESULT: Works, but the first request took {first.seconds:.1f}s. Discord only waits")
        print("        3s, so the first suggestion after a quiet moment can come up empty.")
        return 0
    print("RESULT: OK. AniList answers quickly and the suggestions work from this computer.")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    text = " ".join(args).strip() or "frieren"
    try:
        return asyncio.run(_run(text))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
