"""Public package API: serving a text version in another file format (`format`)."""

import json
import os
import sqlite3
import tempfile

from apps.core.tests.base import BaseTestCase
from apps.package_manager.services.package_formats import csv_to_json, csv_to_sqlite


def _sqlite_rows(content: bytes) -> tuple[list[tuple], list[tuple]]:
    """(column name and type per column, rows) of the ``entries`` table."""
    fd, path = tempfile.mkstemp(suffix=".sqlite")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        db = sqlite3.connect(path)
        try:
            columns = [(row[1], row[2]) for row in db.execute("PRAGMA table_info(entries)")]
            rows = list(db.execute("SELECT * FROM entries ORDER BY rowid"))
        finally:
            db.close()
        return columns, rows
    finally:
        os.unlink(path)


class PackageFormatConverterTests(BaseTestCase):
    def test_csv_to_json_where_ayah_csv_should_key_rows_by_header_with_integer_units(self):
        # Arrange
        content = "surah,ayah,question,answer\n1,1,س,ج\n1,2,,\n".encode()

        # Act
        result = json.loads(csv_to_json(content))

        # Assert
        self.assertEqual(
            [
                {"surah": 1, "ayah": 1, "question": "س", "answer": "ج"},
                {"surah": 1, "ayah": 2, "question": "", "answer": ""},
            ],
            result,
        )

    def test_csv_to_json_where_text_has_commas_and_newlines_should_keep_them(self):
        # Arrange
        content = b'surah,text\n1,"a, b\nc"\n'

        # Act
        result = json.loads(csv_to_json(content))

        # Assert
        self.assertEqual([{"surah": 1, "text": "a, b\nc"}], result)

    def test_csv_to_sqlite_where_ayah_csv_should_store_one_row_per_unit(self):
        # Arrange
        content = "surah,ayah,text\n1,1,أ\n1,2,\n".encode()

        # Act
        columns, rows = _sqlite_rows(csv_to_sqlite(content))

        # Assert
        self.assertEqual([("surah", "INTEGER"), ("ayah", "INTEGER"), ("text", "TEXT")], columns)
        self.assertEqual([(1, 1, "أ"), (1, 2, "")], rows)

    def test_csv_to_sqlite_where_group_template_should_type_range_columns_as_integers(self):
        # Arrange
        content = b"from_surah,from_ayah,to_surah,to_ayah,text\n1,1,1,3,x\n"

        # Act
        columns, rows = _sqlite_rows(csv_to_sqlite(content))

        # Assert
        self.assertEqual(["INTEGER"] * 4 + ["TEXT"], [kind for _name, kind in columns])
        self.assertEqual([(1, 1, 1, 3, "x")], rows)
