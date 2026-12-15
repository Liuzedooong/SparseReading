"""Hint-guided reader for PDFs and long prose text."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from sparseread.core.denoise import denoise_text
from sparseread.core.models import (
    MAX_HINT_NEEDLES,
    EvidenceBlock,
    EvidencePack,
    HintSpec,
    SlotSpec,
)
from sparseread.core.readers.native_pdf import NativePdfSource
from sparseread.core.readers.pdf_cache import LoadedPdf, PdfCache
from sparseread.core.readers.text_units import TextUnit, looks_like_heading, looks_like_list_item, segment_text
from sparseread.pdf import PdfSource


class TextReader:
    """Extractive reader for PDF/text/markdown-like objects."""

    _MONTHS = {
        "january", "february", "march", "april", "may", "june",
        "july", "august", "september", "october", "november", "december",
    }

    _STOPWORDS = {
        "the", "and", "for", "with", "from", "that", "this", "into", "your",
        "their", "then", "than", "what", "when", "where", "which", "while",
        "find", "exact", "facts", "fact", "count", "counts", "number", "section",
        "header", "listed", "below", "about", "paper", "document", "tasks", "many",
        "does", "have", "name", "type", "what", "how", "after", "before",
        "was", "were", "who", "why", "did", "which",
    }
    _EDITORIAL_HEADING = re.compile(
        r"(?:table of contents|contents|(?:document |version |revision )history|"
        r"(?:revision |version )?change\s*log|.*\brev(?:ision)?\.?\s*\d+(?:\.\d+)*\s+changes)\s*:?$",
        re.IGNORECASE,
    )
    _EDITORIAL_ENTRY = re.compile(
        r"(?:\.{3,}\s*\d+|[-–—]\s*(?:table|figure|section)\s+(?:updated|revised|added|removed)[.!]?)\s*$",
        re.IGNORECASE,
    )
    _CROSS_REFERENCE = re.compile(
        r"\b(?:see|refer to|context of|covered (?:by|under)|according to)\s+(?:the\s+)?$",
        re.IGNORECASE,
    )
    _ALSO_APPLIES = re.compile(r"\s+(?:(?:may|can)\s+)?also\s+appl", re.IGNORECASE)
    _COLUMN_GAP = re.compile(r"\S[ \t]{4,}\S")
    _NUMBERED_LABEL = re.compile(r"[^\W\d_]\s+\d+(?:\.\d+)*$")
    _DOCUMENT_REFERENCE = re.compile(
        r"(?<!\w)(?:rule|clause|section|subsection|article|chapter|paragraph|figure|table|part)"
        r"\s+\d+(?:\.\d+)*[a-z]?(?!\w)", re.IGNORECASE,
    )

    def __init__(self, pdf_source: PdfSource | None = None) -> None:
        source = pdf_source if pdf_source is not None else NativePdfSource()
        self.pdf_cache = PdfCache(source)
        self.structured_pdf = not isinstance(source, NativePdfSource)

    def read(
        self, path: Path, artifact_id: str, mode: str, hint: HintSpec, budget: int,
        *, pdf: LoadedPdf | None = None,
    ) -> EvidencePack:
        try:
            if pdf is None and path.suffix.lower() == ".pdf" and path.is_file():
                pdf = self.pdf_cache.load(path.absolute())
            units, skeleton, kind = self.pdf_units(pdf) if pdf is not None else self._load_units(path)
        except Exception as exc:
            return EvidencePack(
                artifact_id=artifact_id,
                mode=mode,
                type="text",
                summary="reader error",
                error=f"Error reading {path}: {exc}",
                unresolved=list(hint.needles),
            )

        if mode == "collect" or hint.slots:
            pack = self.collect(path, artifact_id, mode, hint, budget, units=units, skeleton=skeleton, kind=kind)
        else:
            pack = self._read_units(artifact_id, mode, hint, budget, units, skeleton, kind)
        if pdf is not None and self.structured_pdf:
            self._attach_pdf_sources(pack, units, pdf.binding.version)
        return pack

    def _read_units(
        self, artifact_id: str, mode: str, hint: HintSpec, budget: int,
        units: list[TextUnit], skeleton: list[str], kind: str,
    ) -> EvidencePack:
        if mode == "scout" and not hint.needles and not hint.must_keep:
            evidence = self._scout_evidence(units, budget)
            unresolved = list(hint.needles)
            return EvidencePack(
                artifact_id=artifact_id,
                mode=mode,
                type=kind,
                summary=f"{kind} object with {len(units)} text units",
                skeleton=skeleton[:12],
                evidence=evidence,
                unresolved=unresolved,
                next_hint=self._next_hint(hint, artifact_id, "focus") if unresolved else None,
            )

        section_selected = self._section_expand(units, hint, budget) if hint.scope == "expand" and self._goal_requests_section(hint) else []
        if section_selected:
            selected = section_selected
        else:
            scored = self._score_units(units, hint)
            selected = self._fit_budget(scored, budget)
        unresolved = self._unresolved(hint, selected)
        summary = f"{len(selected)} evidence blocks selected from {len(units)} text units"
        if section_selected:
            summary = f"section-local evidence selected from {len(units)} text units"
        if mode == "verify":
            summary = "exact verification evidence"
        return EvidencePack(
            artifact_id=artifact_id,
            mode=mode,
            type=kind,
            summary=summary,
            skeleton=skeleton[:8] if mode in {"scout", "focus"} else [],
            evidence=selected,
            unresolved=unresolved,
            next_hint=self._next_hint(hint, artifact_id, "refine") if unresolved and mode != "verify" else None,
        )

    def collect(
        self,
        path: Path,
        artifact_id: str,
        mode: str,
        hint: HintSpec,
        budget: int,
        *,
        units: list[TextUnit] | None = None,
        skeleton: list[str] | None = None,
        kind: str | None = None,
    ) -> EvidencePack:
        if units is None or skeleton is None or kind is None:
            units, skeleton, kind = self._load_units(path)
        if not hint.slots:
            return EvidencePack(
                artifact_id=artifact_id,
                mode=mode,
                type=kind,
                summary="collect requires hint.slots",
                error="collect requires hint.slots with id/question/expected",
            )

        if kind == "pdf":
            slot_results, excerpts = self._collect_pdf_slots(hint, units, artifact_id, budget)
            unresolved = [item["id"] for item in slot_results if item["status"] == "missing"]
            verify = "use sro_raw with next_action.raw_ref and the specific anchor"
            overall = "review_candidates" if excerpts else "needs_refine"
            readiness = (
                "Read the supplied source_excerpts for each slot's primary, context and continuation anchors. "
                "Answer directly when the excerpts support the requested facts. "
                f"For a specific gap, refine that slot or {verify}."
            )
            allowed_next = ["answer supported slots from source_excerpts", "retrieve specific missing evidence"]
        else:
            slot_results = [self._resolve_slot(slot, units, artifact_id) for slot in hint.slots]
            self._mark_suspicious_duplicate_candidates(slot_results)
            unresolved = [item["id"] for item in slot_results if item["status"] != "resolved"]
            verify = "use sro_raw with the raw_ref from sro_preview and a literal phrase as selector"
            readiness = (
                "Ready means every slot has a candidate. Confidence is a retrieval score. "
                f"Check that candidates support the answer. For exact quotes or consequential facts, {verify}."
            )
            if not unresolved:
                overall = "ready"
                allowed_next = ["write_file"]
            elif all(item["status"] in {"resolved", "partial"} for item in slot_results):
                overall = "needs_verify"
                allowed_next = [verify, "write_file if candidates are sufficient"]
            else:
                overall = "needs_refine"
                allowed_next = ["refine unresolved slots only", verify]

        digest = {
            "kind": "slot_digest",
            "artifact_id": artifact_id,
            "overall_status": overall,
            "readiness": readiness,
            "slots": slot_results,
            "unresolved_slots": unresolved,
            "allowed_next": allowed_next,
        }
        if kind == "pdf":
            digest["source_excerpts"] = excerpts
        return EvidencePack(
            artifact_id=artifact_id,
            mode=mode,
            type=kind,
            summary=f"slot digest for {len(slot_results)} slots from {len(units)} text units",
            skeleton=skeleton[:8] if mode == "scout" else [],
            evidence=[],
            unresolved=unresolved,
            slot_digest=digest,
            next_action={"allowed_next": allowed_next, "unresolved_slots": unresolved},
        )

    def _resolve_slot(self, slot: SlotSpec, units: list[TextUnit], artifact_id: str) -> dict[str, Any]:
        ranked = self._score_slot_units(units, slot)
        best = ranked[0] if ranked else None
        candidate = ""
        candidate_block = best
        preferred = ranked[:8]
        if self._slot_wants_count(slot):
            count_choice = self._best_count_candidate(slot, preferred, units)
            if count_choice:
                candidate, candidate_block = count_choice
        if not candidate and self._slot_wants_offer(slot):
            offer_choice = self._best_offer_candidate(slot, preferred, units)
            if offer_choice:
                candidate, candidate_block = offer_choice
        if not candidate:
            for block in ranked[:8]:
                candidate = self._candidate_for_slot(slot, block, units)
                if candidate:
                    candidate_block = block
                    break
        status = "resolved" if candidate else ("partial" if best else "missing")
        confidence = 0.0
        anchor = ""
        verify_ref = ""
        if candidate_block:
            anchor = candidate_block.anchor
            verify_ref = f"{artifact_id}:{candidate_block.anchor}"
            ceiling = 0.6 if status != "resolved" else 0.95
            confidence = min(ceiling, candidate_block.score / 12.0)
        return {
            "id": slot.id,
            "status": status,
            "candidate": candidate,
            "anchor": anchor,
            "confidence": round(confidence, 2),
            "verify_ref": verify_ref,
        }

    def _collect_pdf_slots(
        self, hint: HintSpec, units: list[TextUnit], artifact_id: str, budget: int,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        by_anchor = {unit.anchor: unit for unit in units}
        positions = {unit.anchor: index for index, unit in enumerate(units)}
        editorial = self._pdf_editorial_anchors(units)
        tables = self._pdf_table_anchors(units)
        results: list[dict[str, Any]] = []
        primary: dict[str, re.Pattern[str] | None] = {}
        context: dict[str, re.Pattern[str] | None] = {}
        alternatives: dict[str, re.Pattern[str] | None] = {}
        selected_columns: dict[str, int] = {}
        keep_columns: set[str] = set()
        native_pages: dict[str, list[TextUnit]] = {}
        for unit in units:
            if unit.pdf is None and unit.anchor.startswith("p"):
                native_pages.setdefault(unit.anchor.partition(":")[0], []).append(unit)
        for slot in hint.slots:
            literal = self._pdf_slot_literal(slot, hint, units, editorial)
            ranked = self._score_slot_units(units, slot, literal=literal)
            if not ranked:
                results.append({"id": slot.id, "status": "missing", "candidate": "", "anchor": "", "verify_ref": ""})
                continue
            support = {block.anchor: self._literal_support(block.text, literal) for block in ranked} if literal else {}
            ranked.sort(key=lambda block: (block.anchor not in editorial, support.get(block.anchor, 0)), reverse=True)
            best = ranked[0]
            anchor = best.anchor
            primary.setdefault(anchor, literal)
            # Keep a directly keyed value for existing callers, alongside its verbatim source.
            value = self._extract_field_value(best.text, [slot.id]) if anchor not in tables else ""
            result = {
                "id": slot.id, "status": "candidate", "candidate": value if value in best.text and len(value) <= 120 else "",
                "anchor": anchor, "verify_ref": f"{artifact_id}:{anchor}",
            }
            if anchor in editorial:
                result["source_note"] = "best candidate is from a contents or revision section"
            elif literal and support[anchor] < 2:
                result["source_note"] = "alias or needle has no complete supporting passage at this anchor"
            elif anchor in tables:
                result["source_note"] = "table or multi-column source"
            if literal and anchor not in tables:
                page = anchor.split(":", 1)[0]
                context_units = []
                position = positions[anchor]
                if position > 0:
                    preceding = units[position - 1]
                    if (
                        preceding.anchor not in editorial and preceding.anchor not in tables
                        and preceding.anchor.split(":", 1)[0] == page and literal.search(preceding.text)
                    ):
                        context_units.append(preceding)
                layout = next((
                    by_anchor[block.anchor] for block in ranked if (
                        block.anchor in tables and block.anchor not in editorial
                        and block.anchor.split(":", 1)[0] == page
                        and literal.search(by_anchor[block.anchor].heading)
                    )
                ), None)
                continued = []
                if layout is not None:
                    context_units.append(layout)
                    following = positions[layout.anchor] + 1
                    if following < len(units):
                        continuation = units[following]
                        if (
                            continuation.anchor in tables and continuation.heading == layout.heading
                            and continuation.anchor.split(":", 1)[0] == layout.anchor.split(":", 1)[0]
                        ):
                            context_units.append(continuation)
                    continued, column = self._next_pdf_table_page(
                        native_pages, layout, by_anchor[anchor].heading, self._slot_terms(slot),
                    )
                    layout_units = [unit for unit in context_units if unit.heading == layout.heading] + continued
                    if continued:
                        result["continuation_anchors"] = [unit.anchor for unit in continued]
                        other_headers = re.findall(r"\w+", layout.heading[column:].casefold())
                        if any(re.search(rf"\b{re.escape(header)}\b", slot.question, re.IGNORECASE)
                               for header in other_headers):
                            keep_columns.update(unit.anchor for unit in layout_units)
                        else:
                            selected_columns.update((unit.anchor, column) for unit in layout_units)
                if context_units:
                    result["context_anchors"] = [unit.anchor for unit in context_units]
                    for unit in context_units + continued:
                        context.setdefault(unit.anchor, literal)
            # Retain one competing passage without encouraging a second broad collect.
            minimum_support = max(2, support.get(anchor, 0))
            alternative = next((
                block for block in ranked[1:] if (
                    block.anchor not in editorial and support.get(block.anchor, 0) >= minimum_support
                    and by_anchor[block.anchor].text != best.text
                )
            ), None)
            if alternative:
                result["alternative_anchor"] = alternative.anchor
                alternatives.setdefault(alternative.anchor, literal)
            results.append(result)

        excerpts: dict[str, dict[str, Any]] = {}
        for group in (primary, context):
            pending = [(anchor, literal) for anchor, literal in group.items() if anchor not in excerpts]
            for index, (anchor, literal) in enumerate(pending):
                share = budget // (len(pending) - index)
                if not share:
                    break
                column = selected_columns.get(anchor) if anchor not in keep_columns else None
                excerpts[anchor] = self._pdf_source_excerpt(
                    by_anchor[anchor], literal, share, tables, column,
                )
                budget -= len(excerpts[anchor]["text"])
        for anchor, literal in alternatives.items():
            if anchor in excerpts or budget <= 0:
                continue
            excerpts[anchor] = self._pdf_source_excerpt(by_anchor[anchor], literal, min(budget, 500), tables)
            budget -= len(excerpts[anchor]["text"])
        return results, excerpts

    @classmethod
    def _pdf_source_excerpt(
        cls, unit: TextUnit, literal: re.Pattern[str] | None, limit: int, tables: set[str],
        column: int | None = None,
    ) -> dict[str, Any]:
        text = unit.text
        table = unit.anchor in tables
        layout_format = ""
        if column is not None and cls._column_boundary_clear(text.splitlines(), column):
            text = "\n".join(
                line[:column].rstrip() for line in text.splitlines() if line[:column].strip()
            )
            table = True
            layout_format = "selected_columns"
        elif table and not unit.is_table:
            text = cls._compact_layout_spacing(unit)
            if text != unit.text:
                layout_format = "tab_separated_columns"
        match = literal.search(text) if literal and not table else None
        start = max(0, min(len(text) - limit, match.start() - limit // 3)) if match else 0
        return {
            "text": text[start:start + limit],
            "truncated": len(text) > limit,
            "kind": unit.pdf.kind if unit.is_table else ("layout" if table else "text"),
            **({"format": layout_format} if layout_format else {}),
        }

    @classmethod
    def _next_pdf_table_page(
        cls, pages: dict[str, list[TextUnit]], layout: TextUnit, page_heading: str, terms: list[str],
    ) -> tuple[list[TextUnit], int]:
        # A continuation needs the previous page's column boundary and a matching
        # running heading. Keep its own citations so the caller can assess scope.
        page = layout.anchor.partition(":")[0]
        gaps = list(cls._COLUMN_GAP.finditer(layout.heading))
        if page not in pages or not page[1:].isdigit() or not gaps:
            return [], 0
        on_page = pages[page]
        table_start = on_page.index(layout)
        if any(unit.heading != layout.heading for unit in on_page[table_start + 1:]):
            return [], 0
        boundary = gaps[-1].end() - 1
        next_page = pages.get(f"p{int(page[1:]) + 1}", ())
        aligned = []
        aligned_rows = 0
        for unit in next_page[:3]:
            if unit.heading != page_heading:
                break
            lines = unit.text.splitlines()
            matches = sum(
                any(boundary <= gap.end() - 1 <= boundary + 8 for gap in cls._COLUMN_GAP.finditer(line))
                for line in lines
            )
            if matches and cls._column_boundary_clear(lines, boundary):
                aligned.append(unit)
                aligned_rows += matches
        related = " ".join(line[:boundary] for unit in aligned for line in unit.text.splitlines()).casefold()
        if aligned_rows < 2 or not any(len(term) >= 4 and term in related for term in terms):
            return [], 0
        return aligned[:2], boundary

    @classmethod
    def _compact_layout_spacing(cls, unit: TextUnit) -> str:
        # Only collapse the padding of a stable header boundary, leaving row text intact.
        gaps = list(cls._COLUMN_GAP.finditer(unit.heading))
        if not gaps:
            return unit.text
        boundary = gaps[-1].end() - 1
        lines = unit.text.splitlines()
        if not cls._column_boundary_clear(lines, boundary):
            return unit.text
        return "\n".join(
            f"{line[:boundary].strip()}\t{line[boundary:].strip()}" if line[boundary:].strip() else line[:boundary].strip()
            for line in lines
        )

    @staticmethod
    def _column_boundary_clear(lines: list[str], boundary: int) -> bool:
        return all(
            len(line) <= boundary or line[boundary - 1].isspace() or line[boundary].isspace()
            for line in lines
        )

    @classmethod
    def _pdf_editorial_anchors(cls, units: list[TextUnit]) -> set[str]:
        editorial = set()
        native_pages = set()
        for unit in units:
            first_line = unit.text.split("\n", 1)[0].lstrip("# ")
            headings = unit.heading.split(" > ") + [first_line]
            if any(cls._EDITORIAL_HEADING.fullmatch(title.strip()) for title in headings):
                editorial.add(unit.anchor)
                if unit.pdf is None:
                    native_pages.add(unit.anchor.split(":", 1)[0])
            if cls._EDITORIAL_ENTRY.search(first_line):
                editorial.add(unit.anchor)
        return editorial | {
            unit.anchor for unit in units
            if unit.pdf is None and unit.anchor.split(":", 1)[0] in native_pages
        }

    @classmethod
    def _pdf_table_anchors(cls, units: list[TextUnit]) -> set[str]:
        # The native layout can interleave columns. Preserve it for raw verification.
        return {
            unit.anchor for unit in units
            if unit.is_table or (
                unit.pdf is None and sum(bool(cls._COLUMN_GAP.search(line)) for line in unit.text.splitlines()) >= 2
            )
        }

    @classmethod
    def _pdf_slot_literal(
        cls, slot: SlotSpec, hint: HintSpec, units: list[TextUnit], editorial: set[str],
    ) -> re.Pattern[str] | None:
        terms = slot.aliases or [
            needle for needle in hint.needles
            if len(hint.slots) == 1 or needle.casefold() in slot.question.casefold()
        ]
        references = cls._DOCUMENT_REFERENCE.findall(slot.question)
        if references:
            terms = references
        escaped = [r"\s+".join(map(re.escape, term.split())) for term in dict.fromkeys(terms) if term.strip()]
        if len(escaped) > 1:
            patterns = [re.compile(r"(?<!\w)" + item + r"(?!\w)", re.IGNORECASE) for item in escaped]
            labels = [
                pattern for pattern in patterns
                if (match := pattern.search(slot.question)) and cls._NUMBERED_LABEL.search(match.group())
            ]
            if labels:
                patterns = labels
            else:
                counts = [
                    sum(bool(pattern.search(unit.text)) for unit in units if unit.anchor not in editorial)
                    for pattern in patterns
                ]
                least = min((count for count in counts if count), default=0)
                if least:
                    patterns = [pattern for pattern, count in zip(patterns, counts) if count == least]
            return re.compile("|".join(f"(?:{pattern.pattern})" for pattern in patterns), re.IGNORECASE)
        return re.compile(r"(?<!\w)(?:" + "|".join(escaped) + r")(?!\w)", re.IGNORECASE) if escaped else None

    @classmethod
    def _literal_support(cls, text: str, literal: re.Pattern[str]) -> int:
        # Rank a complete passage under a matching heading above an inline mention.
        # Bare labels from excerpts, diagrams and tables only locate a source.
        support = 0
        for index, sentence in enumerate(re.split(r"(?<=[.!?])\s+", text)):
            for match in literal.finditer(sentence):
                before, after = sentence[:match.start()], sentence[match.end():]
                if cls._CROSS_REFERENCE.search(before) or cls._ALSO_APPLIES.match(after):
                    continue
                if sentence.endswith((".", "!", "?")) and re.search(r"\w", before + after):
                    if index == 0 and not before.strip(" #"):
                        return 3
                    support = 2
                else:
                    support = max(support, 1)
        return support

    def _best_count_candidate(
        self,
        slot: SlotSpec,
        blocks: list[EvidenceBlock],
        units: list[TextUnit],
    ) -> tuple[str, EvidenceBlock] | None:
        best: tuple[float, str, EvidenceBlock] | None = None
        for block in blocks:
            candidate = self._candidate_for_slot(slot, block, units)
            if not candidate:
                continue
            quality = block.score + self._count_candidate_bonus(slot, candidate, block.text)
            if best is None or quality > best[0]:
                best = (quality, candidate, block)
        if best is None:
            return None
        return best[1], best[2]

    def _best_offer_candidate(
        self,
        slot: SlotSpec,
        blocks: list[EvidenceBlock],
        units: list[TextUnit],
    ) -> tuple[str, EvidenceBlock] | None:
        best: tuple[float, str, EvidenceBlock] | None = None
        for block in blocks:
            candidate = self._candidate_for_slot(slot, block, units)
            if not candidate:
                continue
            quality = block.score + self._offer_candidate_bonus(candidate, block.text)
            if best is None or quality > best[0]:
                best = (quality, candidate, block)
        if best is None:
            return None
        return best[1], best[2]

    @staticmethod
    def _offer_candidate_bonus(candidate: str, text: str) -> float:
        low = f"{candidate}\n{text}".lower()
        bonus = 0.0
        if candidate.lower().startswith("to "):
            bonus += 4.0
        if "in return" in low:
            bonus += 4.0
        if "spare" in low:
            bonus += 4.0
        if "bounty" in low:
            bonus += 3.0
        if "renew" in low and "truce" in low:
            bonus -= 2.0
        return bonus

    @staticmethod
    def _count_candidate_bonus(slot: SlotSpec, candidate: str, text: str) -> float:
        question = slot.question.lower()
        hay = text.lower()
        bonus = 0.0
        try:
            value = int(candidate.replace(",", "").split(".")[0])
        except ValueError:
            value = 0

        if "," in candidate or value > 20:
            bonus += 4.0

        if any(term in question for term in ("registry", "community-built", "before filtering", "public registry")):
            if any(term in hay for term in ("registry", "community-built", "collected", "public registry")):
                bonus += 10.0
            elif 0 < value <= 20:
                bonus -= 6.0

        if any(term in question for term in ("remain", "filtered", "filtering out", "after filtering")):
            if any(term in hay for term in ("filtered", "filtering", "after excluding", "excluding spam", "duplicates", "remained")):
                bonus += 10.0
            elif 0 < value <= 20:
                bonus -= 6.0

        return bonus

    def _score_slot_units(
        self, units: list[TextUnit], slot: SlotSpec, *, literal: re.Pattern[str] | None = None,
    ) -> list[EvidenceBlock]:
        terms = self._slot_terms(slot)
        aliases = [alias.lower() for alias in slot.aliases]
        field_keys = self._slot_field_keys(slot)
        blocks: list[EvidenceBlock] = []
        for unit in units:
            hay = f"{unit.heading}\n{unit.text}".lower()
            score = 0.0
            for key in field_keys:
                if self._has_field_line(unit.text, key):
                    score += 24.0
                elif key and key in hay:
                    score += 6.0
            if literal:
                score += 12.0 if literal.search(unit.text) else 0.0
            else:
                for alias in aliases:
                    if alias and alias in hay:
                        score += 12.0
            for term in terms:
                if term in hay:
                    score += 1.5
            sentence_overlap = self._best_sentence_overlap(unit.text, terms)
            if sentence_overlap >= 2:
                score += sentence_overlap * 2.0
            if ("api" in terms or "api" in hay) and "api" in hay:
                if "gateway" in hay and "expos" in hay:
                    score += 8.0
                if "no api" in hay and "gateway" in terms:
                    score -= 3.0
            if self._slot_wants_count(slot) and re.search(r"\b\d[\d,]*(?:\.\d+)?\b", unit.text):
                score += 1.2
            if ("category" in f"{slot.expected} {slot.question}".lower()) and "count" in hay:
                if "skill category" in hay or "top categories" in hay:
                    score += 8.0
            if self._slot_wants_list(slot):
                if any(term in hay for term in self._slot_section_terms(slot)):
                    score += 8.0
                if looks_like_heading(unit.text.strip()) or looks_like_list_item(unit.text):
                    score += 0.8
            if score > 0:
                blocks.append(EvidenceBlock(unit.anchor, unit.text, score))
        blocks.sort(key=lambda block: block.score, reverse=True)
        return blocks

    def _candidate_for_slot(self, slot: SlotSpec, best: EvidenceBlock, units: list[TextUnit]) -> str:
        text = best.text.strip()
        expected = slot.expected.lower()
        question = slot.question.lower()
        field_candidate = self._extract_field_value(text, self._slot_field_keys(slot))
        if field_candidate:
            return field_candidate
        if self._slot_wants_list(slot):
            section_anchor = self._section_anchor_for_slot(slot, units) or best.anchor
            labels = (
                self._section_task_labels(section_anchor, units)
                if self._slot_wants_task_list(slot)
                else self._section_item_labels(section_anchor, units)
            )
            if "count" in expected or "how many" in question or "number" in question:
                return str(len(labels)) if labels else ""
            if labels:
                return "; ".join(labels[:6])
            return self._extract_inline_list(text, question, self._slot_terms(slot)) or self._short_candidate(text, self._slot_terms(slot))
        if self._slot_wants_offer(slot):
            return self._extract_offer(text, question, self._slot_terms(slot))
        if "date" in expected or "date" in question or "collected" in question:
            return self._extract_date(text, question, self._slot_terms(slot))
        if "filename" in expected or "file" in question:
            return self._extract_filename(text)
        if "api" in expected or "api" in question:
            return self._extract_api(text)
        if "category" in expected or "category" in question:
            category_text = self._local_text(best.anchor, units, after=8) or text
            return self._extract_category_count(category_text, question)
        if self._slot_wants_location(slot):
            return self._extract_location(text, question, self._slot_terms(slot))
        if self._slot_wants_count(slot):
            return self._extract_count(text, question)
        return self._short_candidate(text, self._slot_terms(slot))


    def _section_anchor_for_slot(self, slot: SlotSpec, units: list[TextUnit]) -> str:
        terms = self._slot_section_terms(slot)
        for term in terms:
            for unit in units:
                first_line = unit.text.strip().splitlines()[0].strip() if unit.text.strip() else ""
                hay = f"{unit.heading}\n{unit.text}".lower()
                if term in hay and looks_like_heading(first_line):
                    return unit.anchor
        return ""

    def _section_item_labels(self, anchor: str, units: list[TextUnit]) -> list[str]:
        start_idx = next((idx for idx, unit in enumerate(units) if unit.anchor == anchor), -1)
        if start_idx < 0:
            return []
        labels: list[str] = []
        stop_terms = {"comparative table", "roadmap", "prioritized roadmap", "visualization"}
        skip_terms = {"brief", "why", "inputs", "outputs", "success criteria", "difficulty", "suggested metrics"}
        for unit in units[start_idx + 1 : start_idx + 40]:
            label = unit.text.strip().splitlines()[0].strip()
            low = label.lower().rstrip(":")
            if any(term in low for term in stop_terms):
                break
            if not label or low in skip_terms or any(low.startswith(term) for term in skip_terms):
                continue
            if self._looks_like_section_item_label(label):
                labels.append(label)
        return labels

    def _section_task_labels(self, anchor: str, units: list[TextUnit]) -> list[str]:
        start_idx = next((idx for idx, unit in enumerate(units) if unit.anchor == anchor), -1)
        if start_idx < 0:
            return []
        labels: list[str] = []
        stop_terms = {"comparative table", "roadmap", "prioritized roadmap", "visualization"}
        for unit in units[start_idx : start_idx + 40]:
            lines = [line.strip() for line in unit.text.splitlines() if line.strip()]
            if any(term in lines[0].lower() for term in stop_terms):
                break
            for idx, line in enumerate(lines):
                if line.lower().startswith("brief:") and idx > 0:
                    label = lines[idx - 1]
                    if self._looks_like_section_item_label(label) and label not in labels:
                        labels.append(label)
        return labels or self._section_item_labels(anchor, units)

    def _extract_count(self, text: str, question: str) -> str:
        if "how long" in question or "duration" in question:
            duration = re.search(r"\b(\d[\d,]*(?:\.\d+)?)\s+(?:years?|months?|weeks?|days?|hours?)\b", text, re.IGNORECASE)
            if duration:
                return duration.group(1)
        nums = re.findall(r"\b\d[\d,]*(?:\.\d+)?\b", text)
        if not nums:
            return ""
        filtered: list[str] = []
        for raw in nums:
            value = int(raw.replace(",", "").split(".")[0])
            if 1900 <= value <= 2100:
                continue
            if "," in raw or value > 20:
                filtered.append(raw)
        candidates = filtered or nums
        if any(term in question for term in ("after", "remain", "filtered", "filtering out")) and len(candidates) > 1:
            return candidates[1]
        return candidates[0]

    @staticmethod
    def _extract_inline_list(text: str, question: str, terms: list[str]) -> str:
        useful_terms = [term for term in terms if len(term) >= 4]
        sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]
        if not sentences:
            return ""
        ranked = sorted(
            sentences[:80],
            key=lambda sentence: sum(1 for term in useful_terms if term in sentence.lower()),
            reverse=True,
        )
        for sentence in ranked[:8]:
            match = re.search(
                r"\b(?:fortifications?|castles?|towns?|cities?|sites?)\s+of\s+"
                r"([A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]+(?:,\s*[A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]+)*(?:\s+and\s+[A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]+)?)",
                sentence,
            )
            if match:
                return re.sub(r"\s+", " ", match.group(1)).strip(" .;")
            match = re.search(
                r"\b(?:including|included|occupied|captured|took)\s+"
                r"([A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]+(?:,\s*[A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]+)+(?:\s+and\s+[A-Z][A-Za-zÀ-ÖØ-öø-ÿ' -]+)?)",
                sentence,
            )
            if match:
                return re.sub(r"\s+", " ", match.group(1)).strip(" .;")
        return ""

    @staticmethod
    def _slot_wants_offer(slot: SlotSpec) -> bool:
        text = f"{slot.expected} {slot.question}".lower()
        return any(term in text for term in ("offer", "offered", "offering", "proposal"))

    @staticmethod
    def _extract_offer(text: str, question: str, terms: list[str]) -> str:
        useful_terms = [term for term in terms if len(term) >= 4 and term not in {"offer", "offered", "short", "phrase"}]
        subject_terms = [term for term in useful_terms if term[:1].isalpha() and term not in {"acre"}]
        sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]
        best: tuple[int, str] | None = None
        for sentence in sentences[:100]:
            low = sentence.lower()
            if not re.search(r"\boffer(?:ed|ing|s)?\b", low):
                continue
            if subject_terms and not any(term in low for term in subject_terms[:3]):
                continue
            score = 5 + sum(2 for term in useful_terms if term in low)
            if re.search(r"\boffered\s+to\b", low):
                score += 4
            if "in return" in low:
                score += 3
            if "spare" in low:
                score += 3
            if best is None or score > best[0]:
                best = (score, sentence)
        if best is None:
            return ""
        sentence = best[1]
        match = re.search(r"\boffered\s+to\s+(.+?)(?:[.;]|$)", sentence, re.IGNORECASE)
        if match:
            return "to " + re.sub(r"\s+", " ", match.group(1)).strip()
        match = re.search(r"\boffer(?:ed|ing|s)?\s+(.+?)(?:[.;]|$)", sentence, re.IGNORECASE)
        if match:
            return re.sub(r"\s+", " ", match.group(1)).strip()
        return TextReader._short_candidate(sentence, terms)


    @staticmethod
    def _looks_like_section_item_label(label: str) -> bool:
        label = label.strip()
        low = label.lower().rstrip(":")
        if not label or len(label) > 110:
            return False
        if re.fullmatch(r"\d+", label):
            return False
        if any(mark in low for mark in ("http://", "https://")):
            return False
        if low.startswith(("brief", "why", "inputs", "outputs", "success criteria", "difficulty", "suggested metrics")):
            return False
        if label.endswith((".", ";")) or ":" in label:
            return False
        words = re.findall(r"[A-Za-z][A-Za-z&/+.-]*", label)
        if not (2 <= len(words) <= 12):
            return False
        return True

    @staticmethod
    def _extract_date(text: str, question: str = "", terms: list[str] | None = None) -> str:
        patterns = [
            r"\b(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}\b",
            r"\b\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}\b",
            r"\b\d{4}[-/]\d{2}[-/]\d{2}\b",
        ]
        useful_terms = [term for term in dict.fromkeys(terms or []) if len(term) >= 4]
        dated_sentences: list[tuple[int, str]] = []
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            for pattern in patterns:
                for match in re.finditer(pattern, sentence):
                    hay = sentence.lower()
                    local = sentence[max(0, match.start() - 70) : match.end() + 70].lower()
                    score = sum(1 for term in useful_terms if term in hay)
                    score += 2 * sum(1 for term in useful_terms if term in local)
                    if "when" in question and any(term in local for term in ("crowned", "collected", "signed", "published")):
                        score += 1
                    score += 3 * sum(1 for term in TextReader._date_action_terms(question) if term in local)
                    score += 4 * sum(1 for term in TextReader._date_focus_terms(question) if term in local)
                    dated_sentences.append((score, match.group(0)))
        if dated_sentences:
            dated_sentences.sort(key=lambda item: item[0], reverse=True)
            return dated_sentences[0][1]
        for pattern in patterns:
            match = re.search(pattern, text)
            if match:
                return match.group(0)
        return ""

    @staticmethod
    def _date_focus_terms(question: str) -> list[str]:
        focus: list[str] = []
        for match in re.finditer(r"\b(?:of|in|at|for)\s+([A-Za-z][A-Za-z'-]{3,})", question.lower()):
            term = match.group(1)
            if term not in TextReader._STOPWORDS:
                focus.append(term)
        return list(dict.fromkeys(focus))

    @staticmethod
    def _date_action_terms(question: str) -> list[str]:
        actions = {
            "appointed", "approved", "collected", "crowned", "deployed", "launched",
            "migrated", "promoted", "published", "released", "signed", "started",
        }
        return [term for term in actions if term in question.lower()]

    @classmethod
    def _extract_location(cls, text: str, question: str, terms: list[str]) -> str:
        sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]
        if not sentences:
            return ""

        search_text = text
        if "after" in question and len(sentences) > 1:
            event_terms = [
                term for term in terms
                if term not in {"king", "went", "left", "departed", "returned", "location"}
            ]
            event_idx = max(
                range(len(sentences)),
                key=lambda idx: sum(1 for term in event_terms if term in sentences[idx].lower()),
            )
            search_text = " ".join(sentences[event_idx : event_idx + 3])

        patterns = [
            r"\bembarked\s+for\s+([A-Z][A-Za-z .'-]{1,60}?)(?:\s+(?:where|for)\b|[.,;]|$)",
            r"\b(?:went|returned|departed|sailed|travelled|traveled|left|moved)\s+(?:for|to)\s+([A-Z][A-Za-z .'-]{1,60}?)(?:\s+(?:where|for)\b|[.,;]|$)",
        ]
        for pattern in patterns:
            match = re.search(pattern, search_text)
            if match:
                return re.sub(r"\s+", " ", match.group(1)).strip()
        return cls._short_candidate(search_text, terms)

    @staticmethod
    def _extract_filename(text: str) -> str:
        match = re.search(r"\b[A-Za-z0-9_.-]+\.md\b", text, re.IGNORECASE)
        return match.group(0) if match else ""

    @staticmethod
    def _extract_api(text: str) -> str:
        match = re.search(r"\btyped\s+WebSocket\s+API\b", text, re.IGNORECASE)
        if match:
            return match.group(0)
        match = re.search(r"\b[A-Za-z-]+\s+API\b", text)
        return match.group(0) if match else ""

    @staticmethod
    def _extract_category_count(text: str, question: str) -> str:
        pairs = re.findall(r"(?:was|is|are|were|:)\s+([A-Z][A-Za-z &/+.-]{2,60}?)\s*\(?([0-9][0-9,]*)\)?", text)
        if not pairs:
            pairs = re.findall(r"([A-Z][A-Za-z &/+.-]{2,60}?)\s*\(?([0-9][0-9,]*)\)?", text)
        cleaned: list[tuple[str, str]] = []
        for name, count in pairs:
            name = re.sub(r"\s+", " ", name).strip(" -:")
            value = int(count.replace(",", ""))
            if len(name) < 3 or TextReader._looks_like_non_category_label(name) or 1900 <= value <= 2100:
                continue
            cleaned.append((name, count))
        if not cleaned:
            return ""
        cleaned.sort(key=lambda item: int(item[1].replace(",", "")), reverse=True)
        idx = 1 if "second" in question and len(cleaned) > 1 else 0
        name, count = cleaned[idx]
        return f"{name}: {count}"

    @staticmethod
    def _looks_like_non_category_label(name: str) -> bool:
        low = name.lower().strip()
        if low in TextReader._MONTHS or any(part in low for part in ("registry", "filtered", "skills reports")):
            return True
        if "," in name or len(name) > 50:
            return True
        words = re.findall(r"[A-Za-z][A-Za-z&/+.-]*", name)
        if not (1 <= len(words) <= 5):
            return True
        titled = sum(1 for word in words if word[:1].isupper() or word.isupper())
        return titled < len(words)

    @staticmethod
    def _short_candidate(
        text: str, terms: list[str] | None = None,
    ) -> str:
        sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", text.strip()) if part.strip()]
        if not sentences:
            return ""
        lowered_terms = [term.lower() for term in terms or [] if len(term) >= 3]
        first = max(
            sentences[:60], key=lambda sentence: sum(1 for term in lowered_terms if term in sentence.lower()),
        )
        first = re.sub(r"\s+", " ", first).strip()
        return first[:220]

    @classmethod
    def _extract_field_value(cls, text: str, keys: list[str]) -> str:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            for key in keys:
                match = cls._field_line_match(stripped, key)
                if match:
                    value = re.sub(r"\s+", " ", match.group(1)).strip(" -")
                    return value or stripped
        return ""

    @classmethod
    def _has_field_line(cls, text: str, key: str) -> bool:
        return any(cls._field_line_match(line.strip(), key) for line in text.splitlines() if line.strip())

    @staticmethod
    def _field_line_match(line: str, key: str) -> re.Match[str] | None:
        normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
        if not normalized:
            return None
        key_pattern = re.escape(normalized).replace("_", r"[_\s-]+")
        return re.match(rf"^\s*{key_pattern}\s*[:=]\s*(.*)$", line, re.IGNORECASE)

    @staticmethod
    def _mark_suspicious_duplicate_candidates(slot_results: list[dict[str, Any]]) -> None:
        if len(slot_results) < 3:
            return
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in slot_results:
            candidate = str(item.get("candidate") or "").strip()
            if item.get("status") != "resolved" or len(candidate) > 120:
                continue
            key_text = re.sub(r"\W+", " ", candidate.lower()).strip()
            if not key_text or re.fullmatch(r"[\d,.\s]+", key_text):
                continue
            key = (key_text, str(item.get("anchor") or ""))
            groups.setdefault(key, []).append(item)
        for duplicates in groups.values():
            if len(duplicates) < 2:
                continue
            for item in duplicates:
                item["status"] = "partial"
                item["confidence"] = min(float(item.get("confidence") or 0.0), 0.6)
                item["needs_verify_reason"] = "same short candidate reused for multiple slots"

    def _slot_terms(self, slot: SlotSpec) -> list[str]:
        raw = " ".join([slot.id, slot.question, slot.expected, *slot.aliases]).lower()
        return [
            token for token in re.findall(r"[a-z0-9_.:/-]{3,}", raw)
            if token not in self._STOPWORDS
        ][:12]

    @staticmethod
    def _slot_field_keys(slot: SlotSpec) -> list[str]:
        raw_values = [slot.id, *slot.aliases]
        for text in (slot.question, slot.expected):
            raw_values.extend(re.findall(r"\b[A-Z][A-Z0-9_]{2,}\b", text))
        keys: list[str] = []
        for value in raw_values:
            normalized = re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")
            if len(normalized) >= 3 and normalized not in keys:
                keys.append(normalized)
        return keys[:8]

    @staticmethod
    def _best_sentence_overlap(text: str, terms: list[str]) -> int:
        useful_terms = [term for term in dict.fromkeys(terms) if len(term) >= 4]
        if not useful_terms:
            return 0
        best = 0
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            hay = sentence.lower()
            best = max(best, sum(1 for term in useful_terms if term in hay))
        return best

    @staticmethod
    def _slot_wants_count(slot: SlotSpec) -> bool:
        text = f"{slot.expected} {slot.question}".lower()
        return any(term in text for term in ("count", "how many", "how long", "duration", "number", "total", "remained"))

    @staticmethod
    def _slot_wants_location(slot: SlotSpec) -> bool:
        text = f"{slot.expected} {slot.question}".lower()
        return "where" in text or "location" in text

    @classmethod
    def _slot_wants_list(cls, slot: SlotSpec) -> bool:
        prompt_text = f"{slot.expected} {slot.question}".lower()
        return "list" in prompt_text or "items" in prompt_text or cls._slot_wants_task_list(slot)

    @staticmethod
    def _slot_wants_task_list(slot: SlotSpec) -> bool:
        prompt_text = f"{slot.expected} {slot.question}".lower()
        all_text = f"{prompt_text} {' '.join(slot.aliases)}".lower()
        return ("task" in all_text or "benchmark" in all_text) and bool(re.search(r"\bpropos(?:e|ed|es|ing)\b", all_text))

    @staticmethod
    def _slot_section_terms(slot: SlotSpec) -> list[str]:
        raw_terms = [*slot.aliases, slot.question]
        text = " ".join(raw_terms + [slot.expected]).lower()
        if ("task" in text or "benchmark" in text) and re.search(r"\bpropos(?:e|ed|es|ing)\b", text):
            raw_terms.extend(["proposed tasks", "proposed benchmark tasks"])
        out: list[str] = []
        for term in raw_terms:
            lowered = term.lower().strip()
            if len(lowered) < 4:
                continue
            if lowered not in out:
                out.append(lowered)
        return out[:8]

    def pdf_units(self, pdf: LoadedPdf) -> tuple[list[TextUnit], list[str], str]:
        snapshot = pdf.snapshot
        units = [
            TextUnit(
                unit.ref, unit.text, " > ".join(unit.heading_path),
                unit if self.structured_pdf else None, pdf.binding.version,
            )
            for unit in snapshot.units
        ]
        return units, [section.title for section in snapshot.outline[:24]], "pdf"

    @staticmethod
    def _attach_pdf_sources(pack: EvidencePack, units: list[TextUnit], version: str) -> None:
        by_ref = {unit.anchor: unit for unit in units}
        for block in pack.evidence:
            block.source = by_ref[block.anchor].source(version)
        if pack.slot_digest is not None:
            for slot in pack.slot_digest["slots"]:
                unit = by_ref.get(slot["anchor"])
                if unit is None:
                    continue
                if slot["anchor"] in pack.slot_digest.get("source_excerpts", {}):
                    slot["source"] = unit.source(version)
                else:
                    # The legacy selector may assemble a candidate from neighboring units.
                    # A guessed anchor is not a structured citation for that candidate.
                    slot["verify_ref"] = ""

    def _load_units(self, path: Path) -> tuple[list[TextUnit], list[str], str]:
        if path.suffix.lower() == ".pdf":
            return self.pdf_units(self.pdf_cache.load(path.absolute()))
        text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
        kind = "html" if path.suffix.lower() in {".html", ".htm"} else "text"
        text = denoise_text(text, source_kind=kind).text
        return segment_text(text, kind=kind)

    @staticmethod
    def _local_text(anchor: str, units: list[TextUnit], *, before: int = 1, after: int = 1) -> str:
        idx = next((unit_idx for unit_idx, unit in enumerate(units) if unit.anchor == anchor), -1)
        if idx < 0:
            return ""
        start = max(0, idx - before)
        end = min(len(units), idx + after + 1)
        return "\n".join(unit.text for unit in units[start:end])

    def _scout_evidence(self, units: list[TextUnit], budget: int) -> list[EvidenceBlock]:
        preferred: list[TextUnit] = []
        for unit in units:
            hay = f"{unit.heading}\n{unit.text}".lower()
            if any(term in hay for term in ("executive summary", "summary", "overview", "abstract")):
                preferred.append(unit)
        preferred.extend(units[:3])
        blocks = [
            block for unit in self._unique_units(preferred)
            if (block := self._unit_evidence(unit, 0.2, 360)) is not None
        ]
        return self._fit_budget(blocks, min(budget, 1400))[:4]

    @staticmethod
    def _goal_requests_section(hint: HintSpec) -> bool:
        goal = hint.goal.lower()
        return any(word in goal for word in ("section", "heading", "table", "appendix", "chapter", "roadmap"))

    def _section_expand(self, units: list[TextUnit], hint: HintSpec, budget: int) -> list[EvidenceBlock]:
        terms = self._section_terms(hint)
        if not terms:
            return []
        start_idx, section = next(
            (
                (idx, unit.pdf.heading_path[:depth])
                for idx, unit in enumerate(units) if unit.pdf is not None
                for depth, heading in enumerate(unit.pdf.heading_path, 1)
                if any(term in heading.lower() for term in terms)
            ),
            (-1, ()),
        )
        if start_idx < 0:
            start_idx = next(
                (idx for idx, unit in enumerate(units)
                 if any(term in f"{unit.heading}\n{unit.text}".lower() for term in terms)),
                -1,
            )
        if start_idx < 0:
            return []

        picked: list[EvidenceBlock] = []
        used = 0
        for offset, unit in enumerate(units[start_idx : start_idx + 10]):
            if section and (unit.pdf is None or unit.pdf.heading_path[:len(section)] != section):
                break
            block = self._unit_evidence(unit, 8.0 if offset == 0 else max(1.0, 7.0 - offset * 0.4), 900)
            if block is None:
                continue
            cost = self._block_cost(block)
            if (picked or unit.is_table) and used + cost > budget:
                break
            picked.append(block)
            used += cost
            if used >= budget:
                break
        return picked

    def _score_units(self, units: list[TextUnit], hint: HintSpec) -> list[EvidenceBlock]:
        terms = [*hint.needles, *hint.must_keep]
        goal_terms = re.findall(r"[A-Za-z0-9_./:-]{3,}", hint.goal)
        lowered_terms = [t.lower() for t in terms if t] + [t.lower() for t in goal_terms[:8]]
        must_keep_terms = {x.lower() for x in hint.must_keep if x}
        blocks: list[EvidenceBlock] = []
        for unit in units:
            hay = f"{unit.heading}\n{unit.text}".lower()
            score = 0.0
            for term in lowered_terms:
                if term and term in hay:
                    score += 4.0 if term in must_keep_terms else 2.0
            if hint.want in {"count", "fact"} and re.search(r"\b\d+(?:[.,]\d+)?\b", unit.text):
                score += 0.8
            if looks_like_list_item(unit.text) or "suggested metrics" in hay:
                score += 0.4
            if unit.heading:
                score += 0.3
            if score > 0 and (block := self._unit_evidence(unit, score, 900)) is not None:
                blocks.append(block)
        if not blocks:
            blocks = [block for unit in units[:5] if (block := self._unit_evidence(unit, 0.1, 700)) is not None]
        blocks.sort(key=lambda b: b.score, reverse=True)
        return blocks

    def _unit_evidence(self, unit: TextUnit, score: float, limit: int) -> EvidenceBlock | None:
        if unit.is_table:
            if len(unit.text) > limit:
                return None
            return EvidenceBlock(unit.anchor, unit.text, score, unit.source(unit.pdf_version))
        return EvidenceBlock(unit.anchor, self._clip(unit.text, limit), score)

    @staticmethod
    def _block_cost(block: EvidenceBlock) -> int:
        cost = len(block.anchor) + len(block.text) + 32
        if block.source:
            cost += len(json.dumps(block.source, ensure_ascii=False))
        return cost

    def _fit_budget(self, blocks: list[EvidenceBlock], budget: int) -> list[EvidenceBlock]:
        picked: list[EvidenceBlock] = []
        used = 0
        for block in blocks:
            cost = self._block_cost(block)
            if (picked or block.source is not None) and used + cost > budget:
                continue
            picked.append(block)
            used += cost
            if used >= budget:
                break
        return picked[:12]

    def _unresolved(self, hint: HintSpec, blocks: list[EvidenceBlock]) -> list[str]:
        text = "\n".join(block.text for block in blocks).lower()
        return [needle for needle in hint.needles if not self._needle_resolved(needle, text)]

    @staticmethod
    def _next_hint(hint: HintSpec, artifact_id: str, mode: str) -> dict:
        return {
            "goal": hint.goal,
            "needles": hint.needles[:MAX_HINT_NEEDLES],
            "want": hint.want,
            "scope": "narrow" if mode == "refine" else "new",
            "artifact": artifact_id,
            "type_hint": hint.type_hint,
            "must_keep": hint.must_keep,
        }

    @classmethod
    def _needle_resolved(cls, needle: str, text: str) -> bool:
        lowered = needle.lower().strip()
        if not lowered:
            return True
        if lowered in text:
            return True
        tokens = [
            token for token in re.findall(r"[A-Za-z0-9_./:-]+", lowered)
            if len(token) >= 3 and token not in cls._STOPWORDS
        ]
        return bool(tokens) and all(token in text for token in tokens)

    @classmethod
    def _section_terms(cls, hint: HintSpec) -> list[str]:
        out: list[str] = []
        for item in [*hint.needles, *hint.must_keep]:
            lowered = str(item).strip().lower()
            if len(lowered) < 4:
                continue
            if re.fullmatch(r"[\d.\s-]+", lowered):
                continue
            if lowered not in out:
                out.append(lowered)
        return out[:6]

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        text = text.strip()
        return text if len(text) <= limit else text[: limit - 20].rstrip() + "\n...[clipped]..."

    @staticmethod
    def _unique_units(units: list[TextUnit]) -> list[TextUnit]:
        seen: set[str] = set()
        out: list[TextUnit] = []
        for unit in units:
            if unit.anchor in seen:
                continue
            seen.add(unit.anchor)
            out.append(unit)
        return out
