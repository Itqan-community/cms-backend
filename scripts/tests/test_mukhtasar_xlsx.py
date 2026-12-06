"""The row mapping of scripts/mukhtasar_xlsx.py; plain data, so it runs without openpyxl or the network."""

import importlib.util
from pathlib import Path
import sys

_SPEC = importlib.util.spec_from_file_location(
    "mukhtasar_xlsx", Path(__file__).resolve().parents[1] / "mukhtasar_xlsx.py"
)
mukhtasar_xlsx = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = mukhtasar_xlsx  # dataclasses look their module up while it loads
_SPEC.loader.exec_module(mukhtasar_xlsx)

LanguageContent = mukhtasar_xlsx.LanguageContent


def _row(kind, sura=0, aya=0, text=None, **extra):
    return {"id": extra.get("id", 1), "sura": sura, "aya": aya, "type": kind, "nass_7": text, **extra}


def _arabic():
    return LanguageContent(
        tafsir={(2, 5): "تفسير 2:5", (2, 6): "تفسير 2:6"},
        rabt={(2, 5): "ربط قبل 2:6", (2, 6): ""},
        objectives={2: "مقصد البقرة"},
        benefits={(2, 5): ["• فائدة أولى", "• فائدة ثانية"], (2, 6): ["• فائدة أولى"]},
    )


def _english():
    return LanguageContent(
        tafsir={(2, 5): "Tafsir 2:5", (2, 6): "Tafsir 2:6"},
        rabt={(2, 5): "Link before 2:6"},
        objectives={2: "Objective of Al-Baqarah"},
    )


def test_map_rows_where_rabt_follows_an_ayah_should_point_at_that_ayahs_rabt_cell():
    # Arrange — the linking passage before 2:6 is stored on 2:5
    rows = [_row("tafsir", 2, 5), _row("rabt"), _row("tafsir", 2, 6)]

    # Act
    sources, unmatched = mukhtasar_xlsx.map_rows(rows, _arabic())

    # Assert
    assert [(s.kind, s.key) for s in sources] == [("tafsir", (2, 5)), ("rabt", (2, 5)), ("tafsir", (2, 6))]
    assert unmatched == []


def test_map_rows_where_benefit_text_repeats_should_match_each_row_to_a_different_line():
    # Arrange — the same benefit is on 2:5 and 2:6; whitespace differs from the asset
    rows = [
        _row("fawaed", text="•  فائدة أولى"),
        _row("fawaed", text="• فائدة ثانية"),
        _row("fawaed", text="• فائدة أولى "),
    ]

    # Act
    sources, unmatched = mukhtasar_xlsx.map_rows(rows, _arabic())

    # Assert
    assert [s.key for s in sources] == [(2, 5, 0), (2, 5, 1), (2, 6, 0)]
    assert unmatched == []


def test_map_rows_where_benefit_is_not_in_the_asset_should_keep_the_template_and_report_it():
    # Arrange
    rows = [_row("tafsir", 2, 5), _row("fawaed", text="• فائدة غير موجودة")]

    # Act
    sources, unmatched = mukhtasar_xlsx.map_rows(rows, _arabic())

    # Assert
    assert sources[1].kind == "template"
    assert unmatched == [1]


def test_build_rows_where_a_language_lacks_an_asset_should_fall_back_to_the_template_for_english_only():
    # Arrange — headings and benefits have no English or Japanese asset
    rows = [
        _row("meta", text="التَّفْسِيرُ:", meta_type="word_tafsir"),
        _row("maqased", 2, text="old objective"),
        _row("tafsir", 2, 5, text="old tafsir"),
        _row("fawaed", text="• فائدة أولى"),
    ]
    template_text = {
        "ar": ["التَّفْسِيرُ:", "old objective", "old tafsir", "• فائدة أولى"],
        "en": ["Explanation:", "Old objective", "Old tafsir", "Old benefit"],
    }
    contents = {"ar": _arabic(), "en": _english(), "ja": LanguageContent(tafsir={(2, 5): "タフスィール"})}

    # Act
    out, summary, unmatched = mukhtasar_xlsx.build_rows(rows, template_text, contents, ["ar", "en", "ja"])

    # Assert
    texts = [line[len(mukhtasar_xlsx.STRUCTURE_COLUMNS) :] for line in out]
    assert texts == [
        ["التَّفْسِيرُ:", "Explanation:", None],
        ["مقصد البقرة", "Objective of Al-Baqarah", None],
        ["تفسير 2:5", "Tafsir 2:5", "タフスィール"],
        ["• فائدة أولى", "Old benefit", None],
    ]
    assert (summary.from_assets["ja"], summary.empty["ja"]) == (1, 3)
    assert unmatched == []


def test_build_rows_where_template_has_numbers_should_copy_the_structure_columns_unchanged():
    # Arrange
    rows = [_row("tafsir", 2, 5, text="old", id=27, part=1, page=2, order_7=27)]

    # Act
    out, _summary, _unmatched = mukhtasar_xlsx.build_rows(
        rows, {"ar": ["old"], "en": [None]}, {"ar": _arabic()}, ["ar"]
    )

    # Assert
    columns = dict(zip(mukhtasar_xlsx.STRUCTURE_COLUMNS, out[0], strict=False))
    assert (columns["id"], columns["sura"], columns["aya"], columns["page"]) == (27, 2, 5, 2)


def test_header_for_where_languages_are_given_should_name_arabic_nass_7_and_suffix_the_others():
    # Act
    header = mukhtasar_xlsx.header_for(["ar", "en", "ja"])

    # Assert
    assert header[-3:] == ["nass_7", "nass_7_en", "nass_7_ja"]


def test_read_language_where_csvs_name_columns_sura_and_aya_should_read_them(tmp_path):
    # Arrange — older asset versions use sura/aya instead of surah/ayah, and may lack rabt
    tafsir = tmp_path / "tafsir.csv"
    tafsir.write_text("sura,aya,text,footnotes\n2,5,تفسير 2:5,\n", encoding="utf-8")
    benefits = tmp_path / "benefits.csv"
    benefits.write_text('sura,aya,text\n2,5,"• فائدة أولى\n• فائدة ثانية"\n', encoding="utf-8")

    # Act
    content = mukhtasar_xlsx.read_language({mukhtasar_xlsx.TAFSIR_SLUG: tafsir, mukhtasar_xlsx.BENEFITS_SLUG: benefits})

    # Assert
    assert content.tafsir == {(2, 5): "تفسير 2:5"}
    assert content.rabt == {(2, 5): ""}
    assert content.benefits == {(2, 5): ["• فائدة أولى", "• فائدة ثانية"]}
