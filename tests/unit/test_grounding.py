"""Deterministic grounding: specifics in the brief must come from the material.

Calibrated live on 2026-09-28 and 2026-10-01 (zero false positives on both
final briefs); the flagged classes come from the cached editorial reviews:
invented figures (a 6.67% mortgage rate, $650 million payments), invented
quotations, and "did not respond to requests for comment".
"""

from __future__ import annotations

from app.briefing.grounding import build_corpus, find_ungrounded, written_text

MATERIAL = [
    "The PCE price index rose 3.4% from a year earlier; core rose 3 percent.",
    "Russia shipped about 4.6 million barrels of diesel, 40% less than a year earlier.",
    "The board approved a $1.3 billion budget, which grew to $2.4bn by December 2024.",
    'Bessent said tariff rates would "go back to exactly where they were," officials said.',
    "A 27-year-old man was arrested under Section 301 rules on August 22.",
]
CORPUS = build_corpus(MATERIAL)


def _brief(body: str) -> str:
    return (
        "# DIMON BRIEF\n## Thursday\n\nEstimated reading time: 18 minutes  \n"
        "Articles reviewed: 50  \nStory clusters: 12 covered, of 39 identified\n\n"
        f"## Title\n\n{body}\n\n## TAKEAWAYS\n\n- Inflation held.\n\n"
        "## ALSO ON THE FRONT AND BUSINESS PAGES\n\n- **Rates at 7.28%** — [WSJ](https://x.test/1)\n\n"
        "## SOURCE HEALTH\n\n- **WSJ**: OK — 10 articles reviewed.\n"
    )


class TestNumbers:
    def test_grounded_figures_in_other_forms_pass(self):
        body = (
            "PCE rose 3.4 percent and core 3%. Russia shipped 4.6mn barrels, 40 percent "
            "less. The budget grew from $1.3bn to $2.4 billion. A 27-year-old was held "
            "on August 22 under Section 301 in 2026."
        )
        assert find_ungrounded(_brief(body), CORPUS) == []

    def test_invented_figures_are_flagged_once_each(self):
        body = "Mortgage rates hit 6.67%, and 6.67% again. Payments of $650 million followed."
        issues = find_ungrounded(_brief(body), CORPUS)
        assert len(issues) == 2
        assert '"6.67%"' in issues[0] and "Mortgage rates hit" in issues[0]
        assert "650" in issues[1]

    def test_machine_frames_and_links_are_ignored(self):
        # 18 minutes / 50 / 39 / 7.28% / 10 live in code-written sections, and
        # the digits inside a URL are not claims.
        body = "See [the Times](https://x.test/article?accessionno=NYTF000020261001ema100048)."
        assert find_ungrounded(_brief(body), CORPUS) == []

    def test_small_counts_and_years_are_not_quantities(self):
        body = "Two judges, then 3 more, met in 2025; the Boeing 737 flew."
        assert find_ungrounded(_brief(body), CORPUS) == []


class TestQuotesAndStockPhrases:
    def test_quote_matches_whatever_its_punctuation(self):
        body = "He said rates would “go back to exactly where they were.”"
        assert find_ungrounded(_brief(body), CORPUS) == []

    def test_invented_quote_is_flagged(self):
        body = "He called it “a doomed strategy for the bank.”"
        issues = find_ungrounded(_brief(body), CORPUS)
        assert len(issues) == 1 and "Quotation" in issues[0]

    def test_short_quoted_terms_are_not_quotations(self):
        body = "Critics call it “woke academia” and a “tool.”"
        assert find_ungrounded(_brief(body), CORPUS) == []

    def test_unsourced_no_comment_line_is_flagged(self):
        body = "Oracle did not respond to requests for comment."
        issues = find_ungrounded(_brief(body), CORPUS)
        assert len(issues) == 1 and "did not respond" in issues[0]


def test_written_text_drops_machine_sections():
    text = written_text(_brief("Body sentence."))
    assert "Body sentence." in text
    assert "SOURCE HEALTH" not in text and "Estimated reading time" not in text


def test_heading_and_list_numbering_is_not_a_figure():
    body = "## 11. A digest section\n\n1) First point.\n12. Twelfth point."
    assert find_ungrounded(_brief(body), CORPUS) == []


def test_helpers_have_public_names_and_private_aliases():
    import app.briefing.grounding as grounding

    pairs = {
        "QUANTITY": "_QUANTITY",
        "QUOTE": "_QUOTE",
        "is_quantity": "_is_quantity",
        "norm_number": "_norm_number",
        "norm_text": "_norm_text",
        "iter_strings": "_strings",
    }
    for public, private in pairs.items():
        assert getattr(grounding, public) is getattr(grounding, private)
