"""Timing entries at each level (ayah, word, sentence), shared by the public API and the gallery.

Word and sentence text is always Fanar's Quran text (the same as the ayah text elsewhere in the
API), never the timing file's own spelling, so there is one source of truth for the text.

The descriptions here are the API reference that developers (and AI coding tools reading the
OpenAPI document) learn the fields from, so they say what each value means and how to use it.
"""

from ninja import Schema
from pydantic import Field

_MS_FROM_START = "milliseconds from the start of the surah's audio file (`audio_url`)"


class AyahTimingEntryOut(Schema):
    """When one ayah is recited in the surah's audio."""

    ayah_key: str = Field(..., description="The ayah, as `surah:ayah`.", examples=["67:1"])
    start_ms: int = Field(..., description=f"Where the ayah starts, in {_MS_FROM_START}.", examples=[5120])
    end_ms: int = Field(..., description=f"Where the ayah ends, in {_MS_FROM_START}.", examples=[11840])
    duration_ms: int = Field(..., description="`end_ms - start_ms`.", examples=[6720])


class WordTimingEntryOut(Schema):
    """When one word is recited. A word the reciter goes back and recites again appears again,
    later in the list, with a higher `order` and a `repetition_type`."""

    ayah_key: str = Field(..., description="The ayah the word belongs to, as `surah:ayah`.", examples=["67:1"])
    order: int = Field(
        ...,
        description=(
            "1-based place of this entry in what was recited of the ayah, repetitions included. "
            "Unique per `ayah_key`; use it to tell a repetition from the first recitation."
        ),
        examples=[1],
    )
    position: int | None = Field(
        None,
        description=(
            "1-based place in the ayah's written text of the (first) word this entry times: the same for a "
            "word and its repetitions, so use it to highlight the word on screen. Null when the entry could "
            "not be placed on the text (rare)."
        ),
        examples=[1],
    )
    end_position: int | None = Field(
        None,
        description=(
            "1-based place of the last written word this entry times. Usually equal to `position`; larger "
            "when the reciter joins words into one timed segment, so highlight `position` to `end_position`. "
            "Null when `position` is."
        ),
        examples=[1],
    )
    text: str = Field(
        "",
        description=(
            "The written word(s) from `position` to `end_position`, in Fanar's Quran text (the same text as "
            "the ayah). Empty when the entry could not be placed."
        ),
        examples=["تَبَٰرَكَ"],
    )
    start_ms: int = Field(..., description=f"Where the word starts, in {_MS_FROM_START}.", examples=[5120])
    end_ms: int = Field(..., description=f"Where the word ends, in {_MS_FROM_START}.", examples=[5790])
    repetition_type: str | None = Field(
        None,
        description=(
            "Why the word is recited again, e.g. `waqf_ibtida` (the reciter stopped and restarted from an "
            "earlier word). Null for a word's first recitation."
        ),
        examples=[None],
    )


class SentenceTimingEntryOut(Schema):
    """When one sentence is recited: a breath group, what the reciter says between two pauses.
    Usually part of one ayah; it can run across ayahs."""

    index: int = Field(..., description="1-based order of the sentence in the surah, in play order.", examples=[1])
    start_ayah_key: str = Field(..., description="The ayah the sentence starts in, as `surah:ayah`.", examples=["67:1"])
    start_position: int | None = Field(
        None,
        description=(
            "1-based place of the sentence's first word in the written text of `start_ayah_key`. Null when "
            "the sentence could not be placed on the text (rare)."
        ),
        examples=[1],
    )
    end_ayah_key: str = Field(
        ...,
        description="The ayah the sentence ends in; the same as `start_ayah_key` unless it runs across ayahs.",
        examples=["67:1"],
    )
    end_position: int | None = Field(
        None,
        description="1-based place of the sentence's last word in the written text of `end_ayah_key`.",
        examples=[5],
    )
    text: str = Field(
        "",
        description=(
            "The sentence's written words, in Fanar's Quran text (the same text as the ayah). Empty when it "
            "could not be placed."
        ),
        examples=["تَبَٰرَكَ ٱلَّذِي بِيَدِهِ ٱلۡمُلۡكُ"],
    )
    start_ms: int = Field(..., description=f"Where the sentence starts, in {_MS_FROM_START}.", examples=[5120])
    end_ms: int = Field(..., description=f"Where the sentence ends, in {_MS_FROM_START}.", examples=[7400])
    repetition_type: str | None = Field(
        None,
        description="Why the sentence is recited again (e.g. `waqf_ibtida`); null for its first recitation.",
        examples=[None],
    )
