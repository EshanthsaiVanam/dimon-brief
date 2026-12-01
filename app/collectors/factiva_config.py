"""Factiva publication configuration.

Behavior is configuration, not hardcoded branching: each publication declares
the display names Factiva may use for it and the sections we want, with
aliases and graceful fallback because section naming differs per title.

``source_name`` keeps the canonical names already used by the database,
dashboard, and briefing composer (``ny_times`` etc.) so Factiva-sourced
articles remain the same four publications they always were.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# Short config keys → canonical DB source names (both spellings accepted).
KEY_ALIASES: dict[str, str] = {
    "wsj": "wsj",
    "wall_street_journal": "wsj",
    "nyt": "nyt",
    "ny_times": "nyt",
    "nytimes": "nyt",
    "wapo": "wapo",
    "washington_post": "wapo",
    "ft": "ft",
    "financial_times": "ft",
}


class FactivaPublicationConfig(BaseModel):
    key: str
    source_name: str
    display_name: str
    # Names Factiva may show for this title on the Newsstand.
    display_names: list[str] = Field(default_factory=list)
    # Sections we want, best first.
    desired_sections: list[str] = Field(default_factory=list)
    # Canonical section -> acceptable alternative labels (case-insensitive).
    section_aliases: dict[str, list[str]] = Field(default_factory=dict)
    front_page_sections: list[str] = Field(default_factory=lambda: ["Front Page"])
    # Section names that identify this paper. Factiva's section vocabularies
    # are publication-specific, so when a column carries no readable
    # publication label its dropdown fingerprints it reliably.
    signature_sections: list[str] = Field(default_factory=list)
    # Factiva source codes for the ``rst=`` restriction. Set only for titles
    # that are not columns on this account's Newsstand and must therefore be
    # collected through the Search Builder (the FT).
    search_source_codes: list[str] = Field(default_factory=list)
    # Leading letters of this paper's accession numbers (the part before the
    # zero padding and date: J000000020260727… → "J"). Factiva codes the
    # publisher into every document id, which makes the prefix a per-row
    # attribution signal that works even when a row renders no source name —
    # the exact hole that let an unlabeled combined page file WSJ and WaPo
    # stories under the NYT (live run 20:27). Exact matches only.
    accession_prefixes: list[str] = Field(default_factory=list)

    @property
    def attribution_names(self) -> list[str]:
        """Names long enough to identify this paper in a search result row.

        Short aliases ("FT", "WP") are excluded: on a mixed results page they
        would match ordinary words and misattribute another paper's article.
        """
        return [name for name in self.display_names if len(name) >= 8]

    def signature_score(self, available: list[str]) -> int:
        """How many of this paper's distinctive sections a column offers."""
        present = {" ".join(a.lower().split()) for a in available}
        return sum(
            1
            for signature in self.signature_sections
            if " ".join(signature.lower().split()) in present
        )

    def matches_display_name(self, text: str) -> bool:
        """Word-boundary match — short aliases like "FT" must not fire inside
        ordinary words ("after", "software")."""
        import re

        probe = " ".join(text.lower().split())
        for name in self.display_names:
            pattern = r"\b" + re.escape(name.lower()).replace(r"\ ", r"\s+") + r"\b"
            if re.search(pattern, probe):
                return True
        return False

    def resolve_section(self, available: list[str], desired: str) -> str | None:
        """Map a desired section onto what this edition actually offers."""
        wanted = [desired, *self.section_aliases.get(desired, [])]
        normalized = {" ".join(a.lower().split()): a for a in available}
        for candidate in wanted:
            key = " ".join(candidate.lower().split())
            if key in normalized:
                return normalized[key]
        # Fallback: substring match (e.g. "Business & Finance" vs "Business/Finance").
        for candidate in wanted:
            key = " ".join(candidate.lower().replace("&", "and").split())
            for available_key, original in normalized.items():
                if key in available_key.replace("&", "and"):
                    return original
        return None

    def is_front_page(self, section: str) -> bool:
        probe = " ".join(section.lower().split())
        return any(fp.lower() in probe for fp in self.front_page_sections)


# Section labels observed in the live Factiva Newsstand dropdowns:
#   WSJ  — Front Page, Business & Finance, Heard On The Street, Worldwide
#   NYT  — Front Page, Business/Financial Desk, Foreign Desk, Arts/Cultural Desk
#   WaPo — Front Page, A Section, Business, Metro, Style
_COMMON_ALIASES: dict[str, list[str]] = {
    "Front Page": ["Page One", "Front Section", "A Section", "A-Section", "News", "Front page"],
    "Business & Finance": [
        "Business and Finance",
        "Business/Finance",
        "Business/Financial Desk",
        "Business",
        "Business & Technology",
        "Companies",
        "Companies & Markets",
        "Heard On The Street",
    ],
    "Markets": [
        "Money & Investing",
        "Markets & Finance",
        "Markets & Investing",
        "Money",
        "Heard On The Street",
    ],
    "Economy": ["Economy & Policy", "US Economy", "Economics", "Financial Desk"],
    "World": [
        "World News",
        "International",
        "World & Nation",
        "The World",
        "Worldwide",
        "Foreign Desk",
    ],
}

# The Washington Post needs its own map; WSJ and NYT share _COMMON_ALIASES and
# must not inherit this. Its dropdown carries NO "World" and no "Economy" entry
# at all — live: Front Page, A Section, Business, Metro, Style — because the
# Post files its national and foreign report in "A Section". That label was
# only ever a FRONT PAGE alias, and resolve_section takes the exact match
# first, so WaPo's literal "Front Page" always won and A Section was
# unreachable from any desired section. WaPo therefore collected Front Page +
# Business alone, landed at 2-4 articles a day, and became the single most
# frequent cause of a drafted brief (sections_missing: ['World'] on 07-29,
# 08-04, 08-05, 08-12 and 08-13 — the last of which drafted an otherwise
# publishable brief).
# "A Section" deliberately stays a Front Page fallback too (for an edition that
# renders no literal Front Page); the collector refuses to visit one resolved
# section twice, so the overlap is harmless.
_WAPO_ALIASES: dict[str, list[str]] = {
    **_COMMON_ALIASES,
    # Genuine world-section names still win when present; A Section is the
    # Post-specific fallback, which is where its foreign copy actually runs.
    "World": [*_COMMON_ALIASES["World"], "A Section", "A-Section"],
}

PUBLICATIONS: dict[str, FactivaPublicationConfig] = {
    "wsj": FactivaPublicationConfig(
        key="wsj",
        source_name="wsj",
        display_name="Wall Street Journal",
        display_names=["The Wall Street Journal", "Wall Street Journal", "WSJ"],
        desired_sections=["Front Page", "Business & Finance", "Markets", "World"],
        section_aliases=_COMMON_ALIASES,
        signature_sections=[
            "Heard On The Street",
            "Corrections & Amplifications",
            "Business & Finance",
            "Worldwide",
            "Exchange",
            "Journal Reports",
        ],
        # Seen live: J… (print Newsstand rows); WSJO… (WSJ Online).
        accession_prefixes=["J", "WSJO", "WSJE"],
    ),
    "nyt": FactivaPublicationConfig(
        key="nyt",
        source_name="ny_times",
        display_name="New York Times",
        display_names=["The New York Times", "New York Times", "NYT"],
        desired_sections=["Front Page", "Business & Finance", "Economy", "World"],
        section_aliases=_COMMON_ALIASES,
        signature_sections=[
            "Business/Financial Desk",
            "Foreign Desk",
            "Arts/Cultural Desk",
            "Arts & Leisure Desk",
            "Book Review",
            "Dining In/Dining Out",
            "Editorial Desk",
            "Metropolitan Desk",
            "Sports Desk",
        ],
        # Seen live: NYTF… (New York Times print).
        accession_prefixes=["NYTF", "NYTFEED"],
    ),
    "wapo": FactivaPublicationConfig(
        key="wapo",
        source_name="washington_post",
        display_name="Washington Post",
        display_names=["The Washington Post", "Washington Post", "WP"],
        desired_sections=["Front Page", "Business & Finance", "Economy", "World"],
        section_aliases=_WAPO_ALIASES,
        signature_sections=[
            "A Section",
            "Local Living",
            "Metro",
            "Style",
            "Obituaries",
            "Food",
            "Travel",
        ],
        # Seen live: WP… (Washington Post print). WAPO… kept for older ids.
        accession_prefixes=["WP", "WPCOM", "WAPO"],
    ),
    "ft": FactivaPublicationConfig(
        key="ft",
        source_name="financial_times",
        display_name="Financial Times",
        display_names=[
            "The Financial Times",
            "Financial Times",
            "Financial Times (FT.Com)",
            "FT",
        ],
        desired_sections=["Front Page", "Companies & Markets", "Markets", "World"],
        section_aliases={
            **_COMMON_ALIASES,
            "Companies & Markets": [
                "Companies and Markets",
                "Business & Finance",
                "Companies",
                "Markets",
            ],
        },
        signature_sections=[
            "Companies & Markets",
            "FT Weekend",
            "Lex",
            "The Big Read",
            "Markets & Investing",
        ],
        # The FT is not a Newsstand column on this account, so it is collected
        # through the Search Builder: ftfta = Financial Times (print),
        # ftcom = FT.com. Override with FACTIVA_FT_SOURCE_CODES if Factiva
        # ever renames them.
        search_source_codes=["ftfta", "ftcom"],
        # Seen live: FTFTA… (FT print). FTFT/FTCOM cover the online edition.
        accession_prefixes=["FTFT", "FTFTA", "FTCOM", "FTCMA"],
    ),
}


def accession_prefix(document_id: str) -> str:
    """The leading letters of an accession number, uppercased ("" if none)."""
    import re

    match = re.match(r"^([A-Za-z]+)", document_id or "")
    return match.group(1).upper() if match else ""


def publication_for_document_id(document_id: str) -> str:
    """Which configured publication an accession number belongs to, or "".

    Exact prefix matches only; an unknown prefix is "no claim", never a
    guess. This is deliberately conservative — the map exists to *veto*
    misattribution, and a wrong veto only loses a row, while a wrong grant
    files one paper's journalism under another masthead.
    """
    prefix = accession_prefix(document_id)
    if not prefix:
        return ""
    for config in PUBLICATIONS.values():
        if prefix in config.accession_prefixes:
            return config.key
    return ""


def attribution_sources() -> list[tuple[str, list[str]]]:
    """Every configured title and the names it may be printed under.

    Used to read a search result row's publication off the row itself, so an
    article is never attributed to a paper that did not publish it.
    """
    return [(config.key, config.attribution_names) for config in PUBLICATIONS.values()]


def resolve_publication_keys(raw: str | list[str]) -> list[str]:
    """Normalize a configured publication list into canonical config keys."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    keys: list[str] = []
    for item in items:
        cleaned = item.strip().lower().replace(" ", "_").replace("-", "_")
        if not cleaned:
            continue
        key = KEY_ALIASES.get(cleaned)
        if key and key not in keys:
            keys.append(key)
    return keys


def get_publication(key: str) -> FactivaPublicationConfig:
    resolved = KEY_ALIASES.get(key.strip().lower(), key.strip().lower())
    return PUBLICATIONS[resolved]


def source_name_for(key: str) -> str:
    return get_publication(key).source_name


# Canonical DB source name -> Factiva config key.
SOURCE_TO_KEY: dict[str, str] = {cfg.source_name: cfg.key for cfg in PUBLICATIONS.values()}
