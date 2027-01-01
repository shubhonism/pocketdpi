"""Draw the output of `pocketdpi demo` as docs/demo.svg, for the README."""

from __future__ import annotations

import re
import subprocess
import sys
from html import escape
from pathlib import Path

LINE, LEFT, TOP, WIDTH = 21, 24, 62, 860


def colour(line: str) -> str:
    if line.startswith("$"):
        return f'<tspan fill="#5cc9ae">$</tspan><tspan fill="#ffffff">{escape(line[1:])}</tspan>'
    if heading := re.match(r"(\d\. .+?)  (\(.+\))$", line):
        title, api = heading.groups()
        return (
            f'<tspan fill="#ffffff" font-weight="700">{escape(title)}</tspan>'
            f'<tspan fill="#7f958d">  {escape(api)}</tspan>'
        )
    text = escape(line)
    for word in ("ACK", "succ", "COMMITTED", "alive"):
        text = re.sub(rf"\b{word}\b", f'<tspan fill="#5cc9ae">{word}</tspan>', text)
    return text.replace("so no payment", '<tspan fill="#f2bd5c">so no payment</tspan>')


def main() -> None:
    command = [sys.executable, "-c", "from pocketdpi.cli import main; main(['demo'])"]
    output = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    lines = ["$ pocketdpi demo", *output.rstrip().splitlines()[:-1]]
    height = TOP + LINE * len(lines) + 12
    rows = "\n".join(
        f'<text x="{LEFT}" y="{TOP + LINE * n}" xml:space="preserve">{colour(line)}</text>'
        for n, line in enumerate(lines)
        if line
    )
    font = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    size = f'width="{WIDTH}" height="{height}"'
    dots = "".join(f'<circle cx="{x}" cy="22" r="6"/>' for x in (26, 46, 66))
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height}" {size}>
<rect {size} rx="10" fill="#101614"/>
<g fill="#3a4a45">{dots}</g>
<g font-family="{font}" font-size="14" fill="#c9d6d1">
{rows}
</g>
</svg>
"""
    Path(__file__).parent.parent.joinpath("docs", "demo.svg").write_text(svg, "utf-8")


if __name__ == "__main__":
    main()
