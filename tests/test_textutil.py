from smartnarrator.textutil import split_spans, trim_edges, trim_span, word_count


def test_trim_edges_strips_whitespace_and_every_quote_style() -> None:
    assert trim_edges('  "Hello," she said.  ') == 'Hello," she said.'
    assert trim_edges("\u201cHello,\u201d") == "Hello,"
    assert trim_edges("\u2018Hi\u2019") == "Hi"
    assert trim_edges("'Hi'") == "Hi"
    assert trim_edges("\u201e\u00abHi\u00bb\u201f") == "Hi"
    assert trim_edges("\n \u201c \u2018 Go. \u2019 \u201d \n") == "Go."
    assert trim_edges("Don\u2019t stop") == "Don\u2019t stop"  # interior marks stay
    assert trim_edges(',\u201d I say resignedly.') == "I say resignedly."  # stranded tag comma
    assert trim_edges("\u201c\u201d") == ""
    assert trim_edges(None) == ""


def test_trim_span_narrows_offsets_and_keeps_all_quote_spans() -> None:
    src = 'x \u201cHi there,\u201d y'
    s, e = trim_span(src, 1, len(src) - 1)
    assert src[s:e] == "Hi there,"
    assert trim_span("  \u201c\u201d ", 0, 5) == (0, 5)


def _pieces(text: str, max_words: int = 20) -> list[str]:
    return [text[a:b] for a, b in split_spans(text, max_words)]


def test_split_spans_leaves_short_text_whole() -> None:
    text = "One two three. Four five six."
    assert split_spans(text) == [(0, len(text))]
    # A little over the target stays whole rather than leaving a stub.
    twelve = "one two three four five six seven eight nine ten eleven twelve."
    assert len(_pieces(f"{twelve} {twelve}")) == 1


def test_split_spans_groups_whole_sentences_near_the_target() -> None:
    ten = "Alpha beta gamma delta epsilon zeta eta theta iota kappa."
    pieces = _pieces(" ".join([ten] * 6))
    assert [word_count(p) for p in pieces] == [20, 20, 20]
    assert all(p.endswith("kappa.") and p.startswith("Alpha") for p in pieces)


def test_split_spans_breaks_a_long_sentence_at_clauses_then_words() -> None:
    clause = "the river ran on past the mill and the old stone bridge"
    text = f"{clause}, {clause}, {clause}, {clause}."
    pieces = _pieces(text)
    assert len(pieces) == 2 and pieces[0].endswith(",")
    words = " ".join(["word"] * 70)
    assert all(15 <= word_count(p) <= 25 for p in _pieces(words))


def test_split_spans_pieces_are_trimmed_and_cover_the_text() -> None:
    ten = "Alpha beta gamma delta epsilon zeta eta theta iota kappa."
    text = "\u201c" + " ".join([ten] * 4) + "\u201d"
    pieces = _pieces(text)
    assert len(pieces) == 2
    assert not pieces[0].startswith("\u201c") and not pieces[-1].endswith("\u201d")
    assert "".join("".join(pieces).split()) == "".join(text.strip("\u201c\u201d").split())
