# /// script
# requires-python = ">=3.13"
# dependencies = ["openpyxl>=3.1", "itqan-cli>=0.8"]
# ///
# itqan-cli 0.10.0 and later installs quran-pm; switch the dependency to "quran-pm>=0.10" once it is on PyPI.
"""Combine Dar Almukhtasar's Fanar assets into their master spreadsheet (B14).

Mukhtasar keeps Al-Mukhtasar in one sheet (e.g. ``mokht7_0.xlsx``): one row per surah heading,
surah objective, ayah explanation, linking passage (rabt) and point of benefit, in their own order.
This script takes that sheet as the template, keeps its structure columns and row order, and fills
the text of each row from the newest published version of their assets on Fanar, one column per
language:

- ``tafsir`` rows: the ayah's ``text`` in Al Mokhtasar - Seventh Edition (``al-mokhtasar``)
- ``rabt`` rows: the ``rabt`` cell of the same asset, which is stored on the ayah before the row
- ``maqased`` rows: Objectives of the Surahs (``surah-objectives-al-mukhtasar``)
- ``fawaed`` rows: Benefits of the verses (``benefits-of-the-verses-from-al-mukhtasar``), where each
  ayah's cell holds its benefits one per line. A row is matched to its ayah and line by its Arabic text
- ``meta`` and ``intro`` rows (surah names and types, headings such as "Explanation:") are not in any
  asset: they keep the template's Arabic and English text, and stay empty in other languages

A row an asset does not cover in a language falls back to the template's text for Arabic and English
and stays empty otherwise; the summary at the end counts these.

Usage::

    uv run scripts/mukhtasar_xlsx.py --template mokht7_0.xlsx --out mukhtasar.xlsx --languages ar,en,ja

``--assets-dir`` reuses files already downloaded with the quran-pm CLI instead of downloading them
(one folder per language, each holding the ``assets/`` folder ``quran-pm add`` makes).
"""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

TAFSIR_SLUG = "al-mokhtasar"
OBJECTIVES_SLUG = "surah-objectives-al-mukhtasar"
BENEFITS_SLUG = "benefits-of-the-verses-from-al-mukhtasar"
SLUGS = (TAFSIR_SLUG, OBJECTIVES_SLUG, BENEFITS_SLUG)

# Template columns, by header name.
COL_SURA, COL_AYA, COL_TYPE, COL_TEXT_AR = "sura", "aya", "type", "nass_7"
STRUCTURE_COLUMNS = (
    "id",
    "sura",
    "part",
    "sura_name",
    "aya",
    "page",
    "type",
    "meta_type",
    "rabt_only",
    "uthmani",
    "order_7",
)
# The template's English text is its last column, whatever its header says.
SOURCE_LANGUAGE = "ar"
TEMPLATE_LANGUAGES = ("ar", "en")


def normalise(text: object) -> str:
    return re.sub(r"\s+", " ", "" if text is None else str(text)).strip()


@dataclass
class LanguageContent:
    """One language's text from the assets, keyed the way the template's rows point at it."""

    tafsir: dict[tuple[int, int], str] = field(default_factory=dict)
    rabt: dict[tuple[int, int], str] = field(default_factory=dict)
    objectives: dict[int, str] = field(default_factory=dict)
    benefits: dict[tuple[int, int], list[str]] = field(default_factory=dict)


def _int(value: object) -> int:
    return int(str(value).strip())


def read_language(files: dict[str, Path]) -> LanguageContent:
    """Read the CSVs of one language; ``files`` maps an asset slug to its CSV (missing slugs are skipped)."""
    content = LanguageContent()
    if path := files.get(TAFSIR_SLUG):
        for row in _csv_rows(path):
            key = _ayah_key(row)
            content.tafsir[key] = row.get("text") or ""
            content.rabt[key] = row.get("rabt") or ""
    if path := files.get(OBJECTIVES_SLUG):
        for row in _csv_rows(path):
            content.objectives[_int(_column(row, "surah", "sura"))] = row.get("text") or ""
    if path := files.get(BENEFITS_SLUG):
        for row in _csv_rows(path):
            lines = [line.strip() for line in re.split(r"\n+", row.get("text") or "") if line.strip()]
            if lines:
                content.benefits[_ayah_key(row)] = lines
    return content


def _column(row: dict[str, str], *names: str) -> str:
    """The first of ``names`` the row has; older asset versions say ``sura``/``aya``."""
    for name in names:
        if row.get(name):
            return row[name]
    raise SystemExit(f"Asset CSV has none of the columns {names}; it has {sorted(row)}")


def _ayah_key(row: dict[str, str]) -> tuple[int, int]:
    return _int(_column(row, "surah", "sura")), _int(_column(row, "ayah", "aya"))


def _csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


@dataclass(frozen=True)
class RowSource:
    """Where a template row's text comes from: an asset and a key in it, or nowhere (keep the template)."""

    kind: str  # "tafsir" | "rabt" | "objective" | "benefit" | "template"
    key: tuple = ()


def map_rows(rows: list[dict[str, object]], arabic: LanguageContent) -> tuple[list[RowSource], list[int]]:
    """Point each template row at its source; returns the sources and the indexes of unmatched benefit rows.

    A benefit row names neither surah nor ayah, so it is found by its Arabic text among the ayahs'
    benefits. Rows with the same text are matched in order, so repeats map to distinct lines.
    """
    benefit_index: dict[str, list[tuple[int, int, int]]] = {}
    for (surah, ayah), lines in sorted(arabic.benefits.items()):
        for position, line in enumerate(lines):
            benefit_index.setdefault(normalise(line), []).append((surah, ayah, position))
    used: Counter[str] = Counter()

    sources: list[RowSource] = []
    unmatched: list[int] = []
    last_ayah: tuple[int, int] | None = None
    for index, row in enumerate(rows):
        kind = normalise(row.get(COL_TYPE))
        if kind == "tafsir":
            last_ayah = (_int(row[COL_SURA]), _int(row[COL_AYA]))
            sources.append(RowSource("tafsir", last_ayah))
        elif kind == "rabt" and last_ayah is not None:
            # The linking passage before an ayah group is kept on the last ayah of the group before it.
            sources.append(RowSource("rabt", last_ayah))
        elif kind == "maqased":
            sources.append(RowSource("objective", (_int(row[COL_SURA]),)))
        elif kind == "fawaed":
            text = normalise(row.get(COL_TEXT_AR))
            candidates = benefit_index.get(text, [])
            if used[text] < len(candidates):
                sources.append(RowSource("benefit", candidates[used[text]]))
                used[text] += 1
            else:
                sources.append(RowSource("template"))
                unmatched.append(index)
        else:
            sources.append(RowSource("template"))
    return sources, unmatched


def text_for(source: RowSource, content: LanguageContent | None) -> str | None:
    """The row's text in one language, or None when that language's assets don't cover it."""
    if content is None or source.kind == "template":
        return None
    if source.kind == "tafsir":
        value = content.tafsir.get(source.key)
    elif source.kind == "rabt":
        value = content.rabt.get(source.key)
    elif source.kind == "objective":
        value = content.objectives.get(source.key[0])
    else:
        surah, ayah, position = source.key
        lines = content.benefits.get((surah, ayah), [])
        value = lines[position] if position < len(lines) else None
    return value if value and value.strip() else None


@dataclass
class Summary:
    from_assets: Counter[str] = field(default_factory=Counter)
    from_template: Counter[str] = field(default_factory=Counter)
    empty: Counter[str] = field(default_factory=Counter)


def build_rows(
    rows: list[dict[str, object]],
    template_text: dict[str, list[object]],
    contents: dict[str, LanguageContent | None],
    languages: list[str],
) -> tuple[list[list[object]], Summary, list[int]]:
    """The output rows: the template's structure columns, then one text column per language."""
    arabic = contents.get(SOURCE_LANGUAGE) or LanguageContent()
    sources, unmatched = map_rows(rows, arabic)
    summary = Summary()
    out = []
    for index, (row, source) in enumerate(zip(rows, sources, strict=True)):
        line = [row.get(column) for column in STRUCTURE_COLUMNS]
        for language in languages:
            value = text_for(source, contents.get(language))
            if value is not None:
                summary.from_assets[language] += 1
            elif language in template_text and template_text[language][index]:
                value = template_text[language][index]
                summary.from_template[language] += 1
            else:
                summary.empty[language] += 1
            line.append(value)
        out.append(line)
    return out, summary, unmatched


def header_for(languages: list[str]) -> list[str]:
    return [
        *STRUCTURE_COLUMNS,
        *(COL_TEXT_AR if lang == SOURCE_LANGUAGE else f"{COL_TEXT_AR}_{lang}" for lang in languages),
    ]


# --- files ---------------------------------------------------------------------------------------


def _cli() -> list[str]:
    """The quran-pm command: `quran-pm`, else its alias `quran`, else `itqan` (its name before
    the rename, which the itqan-cli dependency still installs)."""
    for name in ("quran-pm", "quran", "itqan"):
        found = shutil.which(name) or (Path(sys.executable).with_name(name))
        if Path(found).exists():
            return [str(found)]
    return ["quran-pm"]


def download(languages: list[str], workdir: Path, registry_url: str | None) -> None:
    """Install each language's assets with the quran-pm CLI into ``workdir/<language>/``."""
    for language in languages:
        folder = workdir / language
        folder.mkdir(parents=True, exist_ok=True)
        for slug in SLUGS:
            command = [*_cli(), "add", slug]
            # Arabic is each asset's source language, which the CLI installs without a language; some
            # assets record it by name ("Arabic") rather than code, so naming it would miss them.
            if language != SOURCE_LANGUAGE:
                command += ["--language", language]
            if registry_url:
                command += ["--registry-url", registry_url]
            result = subprocess.run(command, cwd=folder, capture_output=True, text=True, check=False)
            if result.returncode != 0:
                print(f"  {slug} [{language}]: not available ({_last_line(result)})", file=sys.stderr)


def _last_line(result: subprocess.CompletedProcess) -> str:
    lines = (result.stderr or result.stdout or "").strip().splitlines()
    return lines[-1] if lines else f"exit {result.returncode}"


def find_files(folder: Path, language: str) -> dict[str, Path]:
    """The CSV of each asset the CLI installed in ``folder`` (named ``<slug>`` or ``<slug>-<language>``)."""
    files = {}
    for slug in SLUGS:
        for name in (slug, f"{slug}-{language}"):
            matches = sorted((folder / "assets" / name).glob("*.csv"))
            if matches:
                files[slug] = matches[-1]
                break
    return files


def read_template(path: Path):
    from openpyxl import load_workbook

    workbook = load_workbook(path)
    sheet = workbook.worksheets[0]
    values = list(sheet.iter_rows(values_only=True))
    header = [str(cell) if cell is not None else "" for cell in values[0]]
    missing = [column for column in (*STRUCTURE_COLUMNS, COL_TEXT_AR) if column not in header]
    if missing:
        raise SystemExit(f"The template has no {', '.join(missing)} column(s); is it Mukhtasar's sheet?")
    # Cells keep their types (the template stores ids and numbers as numbers), so the copy matches it.
    rows = [dict(zip(header, line, strict=False)) for line in values[1:]]
    english_column = len(header) - 1  # the last column holds the English text
    template_text = {
        "ar": [row.get(COL_TEXT_AR) for row in rows],
        "en": [line[english_column] for line in values[1:]],
    }
    return sheet, rows, template_text


def write_output(path: Path, template_sheet, header: list[str], rows: list[list[object]]) -> None:
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = template_sheet.title
    sheet.sheet_view.rightToLeft = template_sheet.sheet_view.rightToLeft
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    for index in range(1, len(header) + 1):
        letter = get_column_letter(index)
        source = template_sheet.column_dimensions.get(letter)
        if source is not None and source.width:
            sheet.column_dimensions[letter].width = source.width
    sheet.freeze_panes = "A2"
    workbook.save(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--template", type=Path, required=True, help="Mukhtasar's sheet, e.g. mokht7_0.xlsx")
    parser.add_argument("--out", type=Path, required=True, help="Where to write the combined .xlsx")
    parser.add_argument("--languages", default="ar,en", help="Comma-separated language codes (default: ar,en)")
    parser.add_argument("--assets-dir", type=Path, help="Reuse downloads: <dir>/<language>/assets/...")
    parser.add_argument("--registry-url", help="Fanar registry to download from (default: the CLI's)")
    args = parser.parse_args(argv)

    languages = [code.strip() for code in args.languages.split(",") if code.strip()]
    if SOURCE_LANGUAGE in languages:
        languages.remove(SOURCE_LANGUAGE)
    languages.insert(0, SOURCE_LANGUAGE)  # Arabic is always the first text column and drives the matching

    template_sheet, rows, template_text = read_template(args.template)
    with tempfile.TemporaryDirectory() as temp:
        workdir = args.assets_dir or Path(temp)
        if args.assets_dir is None:
            print(f"Downloading {', '.join(SLUGS)} in {', '.join(languages)}…", file=sys.stderr)
            download(languages, workdir, args.registry_url)
        contents: dict[str, LanguageContent | None] = {}
        for language in languages:
            files = find_files(workdir / language, language)
            contents[language] = read_language(files) if files else None
            if not files:
                print(f"  no assets found in {language}", file=sys.stderr)

    out_rows, summary, unmatched = build_rows(rows, template_text, contents, languages)
    write_output(args.out, template_sheet, header_for(languages), out_rows)

    print(f"Wrote {len(out_rows)} rows to {args.out}")
    for language in languages:
        print(
            f"  {language}: {summary.from_assets[language]} from Fanar, "
            f"{summary.from_template[language]} kept from the template, {summary.empty[language]} empty"
        )
    if unmatched:
        print(f"  {len(unmatched)} benefit row(s) not found in {BENEFITS_SLUG}; kept as in the template:")
        for index in unmatched[:10]:
            print(f"    row {index + 2}: {normalise(rows[index].get(COL_TEXT_AR))[:80]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
