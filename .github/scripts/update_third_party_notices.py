"""Regenerate the generated blocks of THIRD_PARTY_NOTICES.md.

Rewrites only the text between the BEGIN/END markers; the hand-written prose
around them is kept as is. Run it from the repository root, with the pixi
`default` environment installed:

    pixi run python .github/scripts/update_third_party_notices.py

Pass `--summary PATH` to write a Markdown summary of the license entries that
are new or changed, with GPL/MPL-family ones flagged for review.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

NOTICES = Path("THIRD_PARTY_NOTICES.md")
PLATFORMS = {"linux-64": "amd64", "linux-aarch64": "arm64"}
NON_PERMISSIVE = re.compile(r"GPL|MPL|Mozilla|General Public|EUPL|CDDL|\bEPL\b")
NO_CHANGES = "- none; see the diff for removed Python packages or license texts"
PIP_LICENSES = [
    "pixi",
    "exec",
    "--spec",
    "pip-licenses",
    "--",
    "pip-licenses",
    "--python",
    ".pixi/envs/default/bin/python",
    "--ignore-packages",
    "transcriber",
    "--no-version",
]


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def block_pattern(name: str) -> re.Pattern[str]:
    return re.compile(
        rf"(<!-- BEGIN {name} -->\n)(.*?)(\n<!-- END {name} -->)",
        re.DOTALL,
    )


def python_block() -> tuple[str, dict[str, str]]:
    text = run(
        [
            *PIP_LICENSES,
            "--with-license-file",
            "--no-license-path",
            "--format=plain-vertical",
            "--with-authors",
            "--with-urls",
        ],
    )
    licenses = {
        p["Name"]: p["License"]
        for p in json.loads(run([*PIP_LICENSES, "--format=json"]))
    }
    return "\n" + text.strip() + "\n", licenses


def conda_block() -> tuple[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    for platform in PLATFORMS:
        packages = json.loads(
            run(["pixi", "list", "-e", "docker", "--platform", platform, "--json"]),
        )
        for p in packages:
            if p["kind"] == "conda":
                found.setdefault(p["name"], {})[platform] = p.get("license") or ""
    rows = ["| Name | License | Platforms |", "| --- | --- | --- |"]
    licenses = {}
    for name in sorted(found):
        per_platform = found[name]
        license_ = " / ".join(
            sorted({lic or "UNKNOWN" for lic in per_platform.values()}),
        )
        if len(per_platform) == len(PLATFORMS):
            where = "both"
        else:
            where = f"{PLATFORMS[next(iter(per_platform))]} only"
        rows.append(f"| {name} | {license_} | {where} |")
        licenses[name] = license_
    return "\n" + "\n".join(rows) + "\n", licenses


def changes(
    section: str,
    licenses: dict[str, str],
    known: set[tuple[str, str]],
) -> list[str]:
    lines = []
    for name, license_ in sorted(licenses.items()):
        if (name, license_) not in known:
            flag = " ⚠️" if NON_PERMISSIVE.search(license_) else ""
            lines.append(f"- {section}: **{name}** — `{license_}`{flag}")
    return lines


def summary(
    old_python: str,
    old_conda: str,
    python_licenses: dict[str, str],
    conda_licenses: dict[str, str],
) -> str:
    # The pip-licenses text lists each package as "name\nlicense\nauthor\n...".
    known_python = {
        (name, license_)
        for name, license_ in python_licenses.items()
        if f"\n{name}\n{license_}\n" in old_python
    }
    # Skip the table's header and separator rows.
    rows = [row for row in old_conda.splitlines() if row.startswith("|")][2:]
    known_conda = {
        (cells[1].strip(), cells[2].strip())
        for cells in (row.split("|") for row in rows)
    }
    removed = sorted({name for name, _ in known_conda} - conda_licenses.keys())
    lines = [
        *changes("Python", python_licenses, known_python),
        *changes("Conda", conda_licenses, known_conda),
        *(f"- Conda: ~~{name}~~ removed" for name in removed),
    ]
    body = [
        "Regenerated `THIRD_PARTY_NOTICES.md` after a `pixi.lock` change.",
        "",
        "New or changed license entries (Python removals show only in the diff):",
        "",
        *(lines or [NO_CHANGES]),
    ]
    if any("⚠️" in line for line in lines):
        body += [
            "",
            (
                "⚠️ marks a GPL/MPL-family license. Check that the hand-written "
                "summaries of non-permissive packages in the file still match."
            ),
        ]
    return "\n".join(body) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--summary", type=Path, help="write a Markdown summary here")
    args = parser.parse_args()

    text = NOTICES.read_text(encoding="utf-8")
    old_python = block_pattern("python").search(text)
    old_conda = block_pattern("conda").search(text)
    if not old_python or not old_conda:
        print(f"{NOTICES}: BEGIN/END markers not found", file=sys.stderr)
        return 1

    new_python, python_licenses = python_block()
    new_conda, conda_licenses = conda_block()
    text = block_pattern("python").sub(lambda m: m[1] + new_python + m[3], text)
    text = block_pattern("conda").sub(lambda m: m[1] + new_conda + m[3], text)
    NOTICES.write_text(text, encoding="utf-8")

    if args.summary:
        args.summary.write_text(
            summary(old_python[2], old_conda[2], python_licenses, conda_licenses),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
