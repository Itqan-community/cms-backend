"""
Places timed words and sentences on our Quran text, so apps and the gallery always show our
text (the single source of truth) and never a timing file's own spelling.

A timing file spells what it times its own way (other diacritics, pause marks attached, and in
format v2 a timed segment can hold several written words). Each entry's text is compared with
the ayah's words letter by letter, ignoring diacritics and marks, and the matching run of words
is its place: ``(first, last)`` word, 1-based in the ayah.

An entry that matches nowhere has no place (``None``): its text is then left empty rather than
shown in the timing file's spelling.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Sequence
import unicodedata

# Letter forms that differ between spellings of the same word.
_STRICT = str.maketrans({"ٱ": "ا", "أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه"})
# A second, looser pass: hamza seats and alifs often differ between orthographies.
_LOOSE = str.maketrans({"ؤ": "و", "ئ": "ي", "ا": None, "ء": None})
# A last pass for Uthmani spellings a file writes in standard spelling: a waw or alif maqsura that
# carries a dagger alif is read as alif (ٱلصَّلَوٰةَ is الصلاة, ٱلتَّوۡرَىٰةَ is التوراة), a small
# yeh or waw is a yeh or waw (ٱلنَّبِيِّـۧنَ is النبيين, دَاوُۥدَ is داوود), a doubled letter is
# one (ٱلَّيۡلِ is الليل), and every alif, alif maqsura and hamza is dropped (شَيۡـٔٗا is شيئا,
# رَءَا is رأى).
_DAGGER_ALIF = "\u0670"
_SMALL_LETTERS = {"\u06e5": "و", "\u06e6": "ي", "\u06e7": "ي"}
_ALIF_SEATS = frozenset("وى")
_SKELETON = str.maketrans(
    {"ا": None, "أ": None, "إ": None, "آ": None, "ٱ": None, "ء": None, "ئ": None, "ؤ": None, "ى": None, "ة": "ه"}
)


def quran_words(ayah_text: str) -> list[str]:
    """The written words of an ayah: its tokens that hold a letter (not a lone mark such as ۞)."""
    return [token for token in ayah_text.split() if any(unicodedata.category(c) == "Lo" for c in token)]


def _letters(text: str) -> str:
    return "".join(c for c in text if unicodedata.category(c) == "Lo").translate(_STRICT)


def _loose(letters: str) -> str:
    return letters.translate(_LOOSE)


def _skeleton(text: str) -> str:
    """The letters of ``text`` in either orthography, alifs and hamzas dropped (see ``_SKELETON``).
    Each word is reduced on its own, so a doubled letter is not merged across two words."""
    return "".join(_skeleton_word(word) for word in text.split())


def _skeleton_word(word: str) -> str:
    letters: list[str] = []
    for c in word:
        if c in _SMALL_LETTERS:
            letters.append(_SMALL_LETTERS[c])
        elif c == _DAGGER_ALIF:
            if letters and letters[-1] in _ALIF_SEATS:
                letters.pop()
        elif unicodedata.category(c) == "Lo":
            letters.append(c)
    reduced = "".join(letters).translate(_SKELETON)
    return "".join(c for i, c in enumerate(reduced) if i == 0 or c != reduced[i - 1])


def _spans(keys: Sequence[str], target: str, low: int, high: int) -> list[tuple[int, int]]:
    """Every run ``keys[i..j]`` (``low <= i <= j < high``) whose letters join up to ``target``."""
    found: list[tuple[int, int]] = []
    for i in range(low, high):
        if not keys[i] or not target.startswith(keys[i]):
            continue
        joined = ""
        for j in range(i, high):
            joined += keys[j]
            if len(joined) >= len(target):
                if joined == target:
                    found.append((i, j))
                break
    return found


def _pick(spans: list[tuple[int, int]], cursor: int) -> tuple[int, int] | None:
    """The run that continues the recitation; else the closest one before it (the reciter went
    back to repeat); else the first one after it (a word was skipped)."""
    if not spans:
        return None
    for span in spans:
        if span[0] == cursor:
            return span
    before = [span for span in spans if span[0] < cursor]
    return before[-1] if before else spans[0]


class TextMatcher:
    """Matches texts against a run of written words (``words``) in recited order: each match
    moves the cursor past the words it took, so a phrase that occurs twice is placed where the
    recitation has reached."""

    def __init__(self, words: Sequence[str]) -> None:
        self.words = list(words)
        self.strict = [_letters(word) for word in self.words]
        self.loose = [_loose(key) for key in self.strict]
        self.skeleton = [_skeleton(word) for word in self.words]
        self.cursor = 0
        self.split_word: int | None = None  # a word whose start was matched, not yet its end
        self.split_done = ("", "")  # the letters of it matched so far, in either spelling

    def match(
        self, text: str, low: int = 0, high: int | None = None, following: str | None = None
    ) -> tuple[int, int] | None:
        """0-based ``(first, last)`` word of ``text`` within ``words[low:high]``, or None.
        ``following`` is the next timed text, if known: it tells a pause inside a word from a
        skipped word."""
        high = len(self.words) if high is None else high
        target = _letters(text)
        if not target:
            return None
        loose = _loose(target)
        # 1. The next part of a word split at the last match.
        span = self._continue_word(target, loose, low, high)
        if span is not None:
            self.cursor = span[1] + 1
            return span
        strict_spans = _spans(self.strict, target, low, high)
        loose_spans = _spans(self.loose, loose, low, high)
        split_word = None
        # 2. The words where the recitation has reached, in either spelling; but not a looser
        #    spelling of the whole word when its letters only start with the text and the next
        #    text goes on with it (مَآ timed as "م" + "ا": "م" is all of it without alifs).
        span = next((sp for sp in strict_spans if sp[0] == self.cursor), None)
        if span is None:
            span = next((sp for sp in loose_spans if sp[0] == self.cursor), None)
            if span is not None and self._starts_word(target, following, low, high):
                span = None
        # 3. The same spelling elsewhere (a repetition, or a skipped word); but not further on
        #    when the word reached starts with it and the next text goes on with that word.
        if span is None:
            span = _pick(strict_spans, self.cursor)
            if span is not None and span[0] > self.cursor and self._starts_word(target, following, low, high):
                span = None
        # 4. The start of the next word (the reciter paused inside it).
        if span is None:
            split_word = self._start_of_word(self.strict, target, low, high)
            if split_word is None:
                split_word = self._start_of_word(self.loose, loose, low, high)
            span = None if split_word is None else (split_word, split_word)
        # 5. A looser spelling elsewhere.
        if span is None:
            span = _pick(loose_spans, self.cursor)
        # 6. The Uthmani spelling of a word the file writes in standard spelling.
        if span is None:
            span = _pick(_spans(self.skeleton, _skeleton(text), low, high), self.cursor)
        self.split_word = split_word
        self.split_done = (target, loose) if split_word is not None else ("", "")
        if span is not None:
            self.cursor = span[1] + 1
        return span

    def accept(self, span: tuple[int, int]) -> None:
        """Takes ``span`` as the next recited words though no text matched it (the file's own
        word number), so the following text is looked for after it."""
        self.cursor = span[1] + 1
        self.split_word = None
        self.split_done = ("", "")

    def _continue_word(self, target: str, loose: str, low: int, high: int) -> tuple[int, int] | None:
        """The word whose start was matched, when ``target`` goes on with it: a reciter's pause
        inside one written word (e.g. لَّوۡمَا timed as "لو" + "ما", or a word in three parts).
        The word stays open until its last letters are matched."""
        split = self.split_word
        if split is None or not low <= split < high:
            return None
        for keys, done, part in ((self.strict, self.split_done[0], target), (self.loose, self.split_done[1], loose)):
            joined = done + part
            if part and keys[split].startswith(joined):
                if joined == keys[split]:
                    self.split_word, self.split_done = None, ("", "")
                else:
                    self.split_done = (self.split_done[0] + target, self.split_done[1] + loose)
                return (split, split)
            # The word's last letters and the whole words after it ("حمن الرحيم").
            if part and joined.startswith(keys[split]):
                rest, last = joined[len(keys[split]) :], split
                while rest and last + 1 < high and rest.startswith(keys[last + 1]):
                    last += 1
                    rest = rest[len(keys[last]) :]
                if not rest and last > split:
                    self.split_word, self.split_done = None, ("", "")
                    return (split, last)
        return None

    def _starts_word(self, target: str, following: str | None, low: int, high: int) -> bool:
        """Whether the word reached starts with ``target`` and ``following`` goes on with it
        (``following`` may also carry the words after it)."""
        word = self.cursor
        rest = _letters(following or "")
        if not rest or not low <= word < high:
            return False
        for keys, part, more in ((self.strict, target, rest), (self.loose, _loose(target), _loose(rest))):
            remainder = keys[word][len(part) :]
            if (
                remainder
                and more
                and keys[word].startswith(part)
                and (more.startswith(remainder) or remainder.startswith(more))
            ):
                return True
        return False

    def _start_of_word(self, keys: list[str], part: str, low: int, high: int) -> int | None:
        """The next word, when ``part`` is only its start."""
        word = self.cursor
        if part and low <= word < high and len(keys[word]) > len(part) and keys[word].startswith(part):
            return word
        return None

    def text(self, span: tuple[int, int]) -> str:
        return " ".join(self.words[span[0] : span[1] + 1])


def place_words(entries: list[dict], ayah_texts: dict[int, str]) -> None:
    """Gives each word entry (play order) our text and its ``position`` / ``end_position`` in the
    ayah. A word the file numbered itself (format v1) keeps that number when its text does not
    match. ``ayah_texts`` maps ayah number to our text, for the entries' surah."""
    matchers: dict[str, TextMatcher | None] = {}
    for index, entry in enumerate(entries):
        key = entry["ayah_key"]
        if key not in matchers:
            ayah_text = ayah_texts.get(int(key.rsplit(":", 1)[-1]))
            matchers[key] = TextMatcher(quran_words(ayah_text)) if ayah_text else None
        matcher = matchers[key]
        following = (
            entries[index + 1]["text"] if index + 1 < len(entries) and entries[index + 1]["ayah_key"] == key else None
        )
        span = matcher.match(entry["text"], following=following) if matcher else None
        known = entry.get("position")
        if span is None and matcher and known and 1 <= known <= len(matcher.words):
            span = (known - 1, known - 1)
            matcher.accept(span)
        if span is None:
            entry.update(position=None, end_position=None, text="")
        else:
            entry.update(position=span[0] + 1, end_position=span[1] + 1, text=matcher.text(span))


def place_sentences(entries: list[dict], ayah_texts: dict[int, str]) -> None:
    """Gives each sentence entry (play order) our text and where it starts and ends:
    ``start_ayah_key`` / ``start_position`` to ``end_ayah_key`` / ``end_position``. It is looked
    for within the ayahs the file says it covers."""
    places: list[tuple[int, int]] = []  # (ayah number, 1-based word) of every word of the surah
    words: list[str] = []
    first_word_of: dict[int, int] = {}  # ayah number -> index of its first word in `words`
    numbers = sorted(ayah_texts)
    for number in numbers:
        first_word_of[number] = len(words)
        for position, word in enumerate(quran_words(ayah_texts[number]), start=1):
            places.append((number, position))
            words.append(word)
    if not numbers:
        for entry in entries:
            entry.update(start_position=None, end_position=None, text="")
        return
    matcher = TextMatcher(words)
    for entry in entries:
        surah, start_ayah = entry["start_ayah_key"].split(":")
        end_ayah = int(entry["end_ayah_key"].split(":")[1])
        start = bisect_left(numbers, int(start_ayah))
        low = first_word_of[numbers[start]] if start < len(numbers) else len(words)
        after = bisect_right(numbers, end_ayah)
        high = first_word_of[numbers[after]] if after < len(numbers) else len(words)
        span = matcher.match(entry["text"], low, high)
        if span is None:
            entry.update(start_position=None, end_position=None, text="")
            continue
        (first_ayah, first_word), (last_ayah, last_word) = places[span[0]], places[span[1]]
        entry.update(
            start_ayah_key=f"{surah}:{first_ayah}",
            start_position=first_word,
            end_ayah_key=f"{surah}:{last_ayah}",
            end_position=last_word,
            text=matcher.text(span),
        )
