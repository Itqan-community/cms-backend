from apps.content.services.quran_text_matching import place_sentences, place_words, quran_words
from apps.core.tests.base import BaseTestCase

# Our text (Uthmani) of Al-Fatiha 1-2, and a timing file's spelling of the same words.
FATIHA = {
    1: "بِسۡمِ ٱللَّهِ ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ",
    2: "ٱلۡحَمۡدُ لِلَّهِ رَبِّ ٱلۡعَٰلَمِينَ",
}


def _words(*items: tuple[str, str] | tuple[str, str, int]) -> list[dict]:
    return [{"ayah_key": item[0], "text": item[1], "position": item[2] if len(item) > 2 else None} for item in items]


def _places(entries: list[dict]) -> list[tuple]:
    return [(e["position"], e["end_position"], e["text"]) for e in entries]


class QuranTextMatchingTests(BaseTestCase):
    def test_place_words_where_spelling_differs_should_serve_our_text(self):
        # Arrange
        entries = _words(("1:1", "بِسْمِ"), ("1:1", "ٱللَّهِ"), ("1:2", "ٱلْعَالَمِينَ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual(_places(entries), [(1, 1, "بِسۡمِ"), (2, 2, "ٱللَّهِ"), (4, 4, "ٱلۡعَٰلَمِينَ")])

    def test_place_words_where_segment_joins_words_should_span_them(self):
        # Arrange
        entries = _words(("1:1", "بِسْمِ ٱللَّهِ"), ("1:1", "ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ ۖ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual(_places(entries), [(1, 2, "بِسۡمِ ٱللَّهِ"), (3, 4, "ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ")])

    def test_place_words_where_reciter_goes_back_should_place_the_repetition_on_the_earlier_word(self):
        # Arrange
        entries = _words(("1:1", "بِسْمِ"), ("1:1", "ٱللَّهِ"), ("1:1", "بِسْمِ"), ("1:1", "ٱللَّهِ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2, 1, 2])

    def test_place_words_where_one_word_is_timed_in_two_parts_should_place_both_on_it(self):
        # Arrange: لَّوۡمَا (Al-Hijr 15:7) timed as "لو" + "ما"
        texts = {7: "لَّوۡمَا تَأۡتِينَا بِٱلۡمَلَٰٓئِكَةِ"}
        entries = _words(("15:7", "لَّوْ"), ("15:7", "مَا"), ("15:7", "تَأْتِينَا"))

        # Act
        place_words(entries, texts)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 1, 2])

    def test_place_words_where_one_word_is_timed_in_three_parts_should_place_all_on_it(self):
        # Arrange: ٱلرَّحۡمَٰنِ timed as "الر" + "حم" + "ن"
        entries = _words(("1:1", "بِسْمِ"), ("1:1", "ٱللَّهِ"), ("1:1", "ٱلرَّ"), ("1:1", "حْمَ"), ("1:1", "نِ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2, 3, 3, 3])
        self.assertEqual({e["text"] for e in entries[2:]}, {"ٱلرَّحۡمَٰنِ"})

    def test_place_words_where_last_part_of_a_word_runs_on_into_the_next_should_span_both(self):
        # Arrange: ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ timed as "الر" + "حمن الرحيم"
        entries = _words(("1:1", "بِسْمِ"), ("1:1", "ٱللَّهِ"), ("1:1", "ٱلرَّ"), ("1:1", "حْمَٰنِ ٱلرَّحِيمِ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual(
            _places(entries),
            [(1, 1, "بِسۡمِ"), (2, 2, "ٱللَّهِ"), (3, 3, "ٱلرَّحۡمَٰنِ"), (3, 4, "ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ")],
        )

    def test_place_words_where_split_word_starts_like_a_later_word_should_keep_it_on_the_word_reached(self):
        # Arrange: مَاذَا (Al-Baqarah 215) timed as "ما" + "ذا", with a whole مَآ later in the ayah
        texts = {215: "يَسۡـَٔلُونَكَ مَاذَا يُنفِقُونَۖ قُلۡ مَآ أَنفَقۡتُم"}
        entries = _words(
            ("2:215", "يَسْأَلُونَكَ"),
            ("2:215", "مَا"),
            ("2:215", "ذَا"),
            ("2:215", "يُنْفِقُونَ"),
            ("2:215", "قُلْ"),
            ("2:215", "مَا"),
            ("2:215", "أَنْفَقْتُمْ"),
        )

        # Act
        place_words(entries, texts)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2, 2, 3, 4, 5, 6])
        self.assertEqual(entries[2]["text"], "مَاذَا")

    def test_place_words_where_word_timed_in_parts_matches_loosely_whole_should_keep_both_parts_on_it(self):
        # Arrange: مَآ (Al-Baqarah 215) timed as "م" + "ا"; "م" alone matches the word if alifs are ignored
        texts = {215: "يَسۡـَٔلُونَكَ مَاذَا يُنفِقُونَۖ قُلۡ مَآ أَنفَقۡتُم"}
        entries = _words(
            ("2:215", "يَسْأَلُونَكَ"),
            ("2:215", "مَاذَا"),
            ("2:215", "يُنْفِقُونَ"),
            ("2:215", "قُلْ"),
            ("2:215", "مَ"),
            ("2:215", "ا"),
            ("2:215", "أَنْفَقْتُمْ"),
        )

        # Act
        place_words(entries, texts)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2, 3, 4, 5, 5, 6])

    def test_place_words_where_word_ends_in_a_segment_of_several_words_should_keep_its_start_on_it(self):
        # Arrange: مَآ أَنفَقۡتُم (Al-Baqarah 215) timed as "م" + "ا أنفقتم"
        texts = {215: "يَسۡـَٔلُونَكَ مَاذَا يُنفِقُونَۖ قُلۡ مَآ أَنفَقۡتُم"}
        entries = _words(
            ("2:215", "يَسْأَلُونَكَ"),
            ("2:215", "مَاذَا"),
            ("2:215", "يُنْفِقُونَ"),
            ("2:215", "قُلْ"),
            ("2:215", "مَ"),
            ("2:215", "ا أَنْفَقْتُمْ"),
        )

        # Act
        place_words(entries, texts)

        # Assert
        self.assertEqual([(e["position"], e["end_position"]) for e in entries][4:], [(5, 5), (5, 6)])

    def test_place_words_where_reciter_repeats_a_word_that_starts_the_next_should_place_the_repetition(self):
        # Arrange: بِسْمِ recited, then بِسْمِ again (not the start of a later word)
        entries = _words(("1:1", "بِسْمِ"), ("1:1", "ٱللَّهِ"), ("1:1", "ٱللَّهِ"), ("1:1", "ٱلرَّحْمَٰنِ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2, 2, 3])

    def test_place_words_where_exact_spelling_is_further_on_should_prefer_the_word_reached(self):
        # Arrange: the same word twice, spelled like ours only the second time (Fatir 35:43)
        texts = {43: "وَمَكۡرَ ٱلسَّيِّيِٕۚ وَلَا يَحِيقُ ٱلۡمَكۡرُ ٱلسَّيِّئُ"}
        entries = _words(("35:43", "وَمَكْرَ"), ("35:43", "ٱلسَّيِّئِ ۚ"))

        # Act
        place_words(entries, texts)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2])

    def test_place_words_where_text_matches_nothing_should_fall_back_to_the_files_position_or_none(self):
        # Arrange: a v1 entry with its own position, then a v2 entry without one
        entries = _words(("1:1", "كَلِمَةٌ", 3), ("1:1", "كَلِمَةٌ"), ("1:9", "بِسْمِ"))

        # Act
        place_words(entries, FATIHA)

        # Assert
        self.assertEqual(_places(entries), [(3, 3, "ٱلرَّحۡمَٰنِ"), (None, None, ""), (None, None, "")])

    def test_place_words_where_placed_by_the_files_position_should_look_for_the_next_word_after_it(self):
        # Arrange: An-Nisa 136 repeats a word; the first is placed by its number only
        ayahs = {136: "يَٰٓأَيُّهَا ٱلَّذِينَ ءَامَنُوٓاْ ءَامِنُواْ بِٱللَّهِ"}
        entries = _words(("4:136", "يا أيها"), ("4:136", "الذين"), ("4:136", "", 3), ("4:136", "ءَامِنُواْ"))

        # Act
        place_words(entries, ayahs)

        # Assert
        self.assertEqual([e["position"] for e in entries], [1, 2, 3, 4])

    def test_quran_words_where_ayah_has_a_lone_mark_should_not_count_it(self):
        # Arrange
        text = "۞ إِنَّ ٱللَّهَ"

        # Act
        words = quran_words(text)

        # Assert
        self.assertEqual(words, ["إِنَّ", "ٱللَّهَ"])

    def test_place_sentences_where_sentence_runs_across_ayahs_should_give_both_ends_in_our_text(self):
        # Arrange
        entries = [
            {"start_ayah_key": "1:1", "end_ayah_key": "1:1", "text": "بِسْمِ ٱللَّهِ"},
            {"start_ayah_key": "1:1", "end_ayah_key": "1:2", "text": "ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ ٱلْحَمْدُ"},
            {"start_ayah_key": "1:2", "end_ayah_key": "1:2", "text": "مَا لَيْسَ هُنَا"},
        ]

        # Act
        place_sentences(entries, FATIHA)

        # Assert
        self.assertEqual(
            [(e["start_ayah_key"], e["start_position"], e["end_ayah_key"], e["end_position"]) for e in entries],
            [("1:1", 1, "1:1", 2), ("1:1", 3, "1:2", 1), ("1:2", None, "1:2", None)],
        )
        self.assertEqual([e["text"] for e in entries], ["بِسۡمِ ٱللَّهِ", "ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ ٱلۡحَمۡدُ", ""])
