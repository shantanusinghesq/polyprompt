"""Deterministic, mode-aware prompt rendering with traceable tactic IDs.

User constraints, exact recency windows, exclusions, and requested output
formats survive every renderer. XML escaping protects section structure;
it is not a claim that prompt injection is solved.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from html import escape

from polyprompt.ir import PromptIR
from polyprompt.mode import ModeDecision
from polyprompt.profile import PlatformProfile

_YEAR_RE = re.compile(r"(20\d{2})\+")


@dataclass
class RewriteResult:
    engine: str
    mode: str
    prompt: str
    tactics: list[str]
    profile_version: str
    mode_source: str = "default"
    mode_reason: str = "profile default (no detection)"


def _recency_phrase(ir: PromptIR) -> str:
    return ir.recency_window or "no specific time constraint"


def _sources_phrase(ir: PromptIR) -> str:
    return ", ".join(ir.source_preferences) or "authoritative, primary sources where possible"


def _render_role_framed(ir: PromptIR, profile: PlatformProfile,
                        mode: str = "deep-research") -> tuple[str, list[str]]:
    chat = mode == "chat"
    lines = [
        ("You are an expert research analyst. Answer the task directly and concisely."
         if chat else "You are an expert research analyst. Conduct deep research on the task below "
         "and produce a structured, well-cited report."),
        "", f"Task: {ir.intent}", "", "Constraints:",
        f"- Time frame: {_recency_phrase(ir)}",
        f"- Depth: {ir.depth} — {ir.reasoning_layers} layer(s) of analysis",
        f"- Sources: {_sources_phrase(ir)}",
    ]
    lines += [f"- {c}" for c in ir.constraints]
    deliverable = (ir.output_format or
                   ("a concise answer with inline citations where needed" if chat else
                    "a structured report with clear sections, key findings, and inline citations"))
    lines += ["", f"Deliverable: {deliverable}."]
    tactics = ["role-framing", "explicit-constraints", "structured-output", "source-preference", "citation-demand"]
    return "\n".join(lines), tactics


def _render_research_plan(ir: PromptIR, profile: PlatformProfile,
                          mode: str = "deep-research") -> tuple[str, list[str]]:
    chat = mode == "chat"
    lines = [f"Research task: {ir.intent}", "",
             ("Answer directly and concisely; no separate research-plan phase is needed."
              if chat else "First outline a brief research plan — the areas you'll investigate and the "
              "source types you'll consult — then carry it out."),
             "", "Scope:", f"- Recency: {_recency_phrase(ir)}",
             f"- Analytical depth: {ir.depth} ({ir.reasoning_layers} layer(s))"]
    if not chat:
        lines.append("- Breadth: survey multiple perspectives and source types")
    lines.append(f"- Sources: {_sources_phrase(ir)}")
    lines += [f"- {c}" for c in ir.constraints]
    output = ir.output_format or ("a concise answer with citations" if chat else
                                  "a comprehensive, well-organized synthesis with citations")
    lines += ["", f"Output: {output}."]
    tactics = (["structured-output"] if chat else ["research-plan", "breadth-directive"])
    tactics += ["source-preference", "citation-demand"]
    return "\n".join(lines), tactics


def _render_xml_sections(ir: PromptIR, profile: PlatformProfile,
                         mode: str = "deep-research") -> tuple[str, list[str]]:
    parts = ["<task>", escape(ir.intent, quote=False), "</task>", "", "<constraints>",
             f"- recency: {escape(_recency_phrase(ir), quote=False)}",
             f"- depth: {escape(ir.depth, quote=False)} — reason through {ir.reasoning_layers} layer(s) before concluding",
             f"- sources: {escape(_sources_phrase(ir), quote=False)}"]
    parts += [f"- {escape(c, quote=False)}" for c in ir.constraints]
    instruction = ("Answer directly and concisely with citations where needed. Flag uncertainty explicitly "
                   "rather than guessing." if mode == "chat" else
                   "Research thoroughly, reason step by step, and synthesize a faithful, well-cited "
                   "answer. Flag uncertainty explicitly rather than guessing.")
    parts += ["</constraints>", "", "<instructions>", instruction, "</instructions>"]
    tactics = ["xml-structure", "reasoning-depth", "uncertainty-flagging", "source-preference", "citation-demand"]
    return "\n".join(parts), tactics


# Retrieval-stage helpers (Perplexity). A RAG engine embeds and keyword-matches
# the query BEFORE any generation, so narrative prose and asserted premises
# steer which documents come back, not merely how the answer reads.

_ASK_RE = re.compile(
    r"\b(what|how|which|why|who|whom|whose|compare|identify|list)\b", re.I
)
_SENT_RE = re.compile(r"(?<=[.?!])\s+")

# "where"/"when" are omitted above on purpose: in prose they are usually
# relativisers ("an exercise WHERE third parties were breached"), so including
# them misclassifies declarative premises as asks. The survivors still relativise
# after a preposition ("an exercise IN WHICH ...", "the basis ON WHICH ..."), so
# a marker is only an ask when it does not directly follow one.
_PREPOSITIONS = frozenset(
    """in of for to at by with on from after before during through under over
    into about against within across""".split()
)


def _is_ask(sentence: str) -> bool:
    """True when the sentence asks something, rather than merely relativising."""
    for match in _ASK_RE.finditer(sentence):
        preceding = re.findall(r"[A-Za-z']+", sentence[: match.start()])
        if not preceding or preceding[-1].lower() not in _PREPOSITIONS:
            return True
    return False

_STOPWORDS = frozenset(
    """a an the and or but of for to in on at by with from as is are was were be been
    being that this these those it its their there here all any both each few more most
    other some such no nor not only own same so than too very can will just should now
    do does did have has had they them he she his her you your we our i me my if then
    else while about across after before during over under between into respective like
    topics thing things etc""".split()
)


def _compress(text: str, seed: list[str], keep: int = 30) -> str:
    """Deterministic keyword compression: drop stopwords, dedupe, cap length.

    `seed` terms are pre-marked as seen so an entity prefix is not repeated.
    """
    seen = {
        word.lower()
        for item in seed
        for word in re.findall(r"[A-Za-z][A-Za-z0-9\-']+", item)
    }
    out: list[str] = []
    for raw in re.findall(r"[A-Za-z][A-Za-z0-9\-']+", text):
        word = raw.lower()
        if word in _STOPWORDS or len(word) < 3 or word in seen:
            continue
        seen.add(word)
        out.append(raw)
        if len(out) >= keep:
            break
    return " ".join(out)


def _clip(text: str, limit: int = 260) -> str:
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat.rstrip(".")
    return flat[:limit].rsplit(" ", 1)[0].rstrip(",.;:") + "..."


def _split_ask_vs_premise(core: str) -> tuple[list[str], list[str]]:
    """Separate the questions from the declarative framing.

    Sentences carrying an ask-marker build the retrieval lead; declaratives are
    demoted to a claim-to-verify line. If nothing parses as an ask, fall back to
    the whole prompt as the lead and demote nothing.
    """
    sentences = [s.strip() for s in _SENT_RE.split(core) if s.strip()]
    ask = [s for s in sentences if _is_ask(s)]
    if not ask:
        return sentences, []
    return ask, [s for s in sentences if not _is_ask(s)]


def _site_operators(ir: PromptIR, profile: PlatformProfile) -> str:
    if not any(op.startswith("site:") for op in profile.source_filter_syntax):
        return ""
    domains = [d for e in ir.entities for d in profile.site_map.get(e, [])]
    if not domains:
        return ""
    return " OR ".join(f"site:{d}" for d in dict.fromkeys(domains))


def _render_concise_query(ir: PromptIR, profile: PlatformProfile,
                          mode: str = "deep-research") -> tuple[str, list[str]]:
    """Perplexity — retrieval-first: keyword lead, operators, demoted premise.

    Unlike the three chat renderers, this one must survive a retrieval stage.
    It therefore (a) leads with the compressed *asks* plus canonical entities,
    (b) scopes first-party claims with site:, (c) demotes declarative premises
    out of the lead, and (d) asks for per-entity decomposition, because one
    embedding cannot represent several sub-questions at once.
    """
    tactics = ["concise-query", "source-preference", "citation-demand"]
    ask, premise = _split_ask_vs_premise(ir.intent)

    operators: list[str] = []
    match = _YEAR_RE.fullmatch(ir.recency_window.strip()) if ir.recency_window else None
    if match and any(op.startswith("after:") for op in profile.source_filter_syntax):
        operators.append(f"after:{int(match.group(1)) - 1}")
        tactics.append("source-filter-operators")

    lead = " ".join(
        part
        for part in (
            " ".join(ir.entities),
            _compress(" ".join(ask), seed=ir.entities),
        )
        if part
    )
    blocks = [lead]
    if ir.recency_window:
        blocks.append(f"recency {ir.recency_window}")
    if operators:
        blocks.append(" ".join(operators))

    sites = _site_operators(ir, profile)
    if sites:
        tactics.append("entity-site-scoping")
        scoped = f"First-party check: ({sites})"
        if operators:
            scoped = f"{scoped} {' '.join(operators)}"
        blocks.append(scoped)

    if premise:
        tactics.append("premise-demotion")
        blocks.append("Claim to verify, do not assume true: " + _clip(" ".join(premise)))

    blocks.extend(f"Constraint: {_clip(constraint)}" for constraint in ir.constraints)

    if len(ir.entities) > 1:
        tactics.append("decomposition")
        blocks.append("Search each separately: " + "; ".join(ir.entities) + ".")

    blocks.append(f"Prefer {_sources_phrase(ir)}. Cite sources.")
    blocks.append(f"Depth: {ir.depth} ({ir.reasoning_layers} layer(s))")
    if mode == "chat":
        blocks.append("Answer concisely.")
    return "\n".join(blocks), tactics


_RENDERERS = {
    "role-framed": _render_role_framed,
    "research-plan": _render_research_plan,
    "xml-sections": _render_xml_sections,
    "concise-query": _render_concise_query,
}


def rewrite(ir: PromptIR, profile: PlatformProfile,
            mode_decision: ModeDecision | None = None) -> RewriteResult:
    if mode_decision is not None:
        mode, source, reason = mode_decision.mode, mode_decision.source, mode_decision.reason
    else:
        mode, source, reason = profile.default_mode, "default", "profile default (no detection)"
    if mode not in ("chat", "deep-research"):
        raise ValueError(f"unsupported mode: {mode!r}")
    renderer = _RENDERERS.get(profile.structure)
    if renderer is None:
        raise ValueError(f"no renderer for structure: {profile.structure!r}")
    constraints = [*ir.constraints, *(f"Exclude: {e}" for e in ir.exclusions)]
    if ir.output_format:
        constraints.append(f"Output format: {ir.output_format}")
    render_ir = replace(ir, constraints=constraints)
    text, tactics = renderer(render_ir, profile, mode)
    if ir.recency_window:
        tactics.append("recency-constraint")
    if ir.constraints:
        tactics.append("disambiguation")
    if mode == "chat":
        tactics.append("length-target")
    return RewriteResult(engine=profile.engine, mode=mode, prompt=text,
                         tactics=list(dict.fromkeys(tactics)), profile_version=profile.version,
                         mode_source=source, mode_reason=reason)
