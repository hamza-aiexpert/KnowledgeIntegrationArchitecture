from open_context.core.ingest.chunker import chunk_sections
from open_context.core.models import Location, Section


def test_short_sections_one_chunk_each_and_never_merged() -> None:
    secs = [
        Section(text="a b c", location=Location(heading_path=("A",))),
        Section(text="d e f", location=Location(heading_path=("B",))),
    ]
    drafts = chunk_sections(secs, 200, 20)
    assert [d.text for d in drafts] == ["a b c", "d e f"]
    assert [d.location.heading_path for d in drafts] == [("A",), ("B",)]


def test_long_section_respects_max_and_covers_all_text() -> None:
    sentences = [f"Sentence number {i} talks about topic {i}." for i in range(200)]
    text = "\n\n".join(" ".join(sentences[i : i + 5]) for i in range(0, 200, 5))
    drafts = chunk_sections([Section(text=text)], 300, 50)
    assert len(drafts) > 10
    assert all(len(d.text) <= 300 for d in drafts)
    joined = " ".join(d.text for d in drafts)
    assert all(s in joined for s in sentences)


def test_overlap_carries_tail_of_previous_chunk() -> None:
    paras = [f"paragraph {i} " + "word " * 30 for i in range(6)]
    drafts = chunk_sections([Section(text="\n\n".join(paras))], 400, 60)
    assert len(drafts) >= 2
    tail = drafts[0].text[-40:].split(" ", 1)[1]
    assert drafts[1].text.startswith(tail.strip()[:10])


def test_giant_word_is_hard_cut() -> None:
    drafts = chunk_sections([Section(text="x" * 1000)], 300, 0)
    assert all(len(d.text) <= 300 for d in drafts)
    assert "".join(d.text for d in drafts) == "x" * 1000
