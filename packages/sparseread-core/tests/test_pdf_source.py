from __future__ import annotations

import os
from dataclasses import replace
from subprocess import CompletedProcess
from pathlib import Path

import pytest

from sparseread import NativePdfSource, PdfLocation, PdfSection, PdfSnapshot, PdfSourceError, PdfUnit, SparseRead, SparseReadConfig
from sparseread.bridge.server import BridgePolicy, SparseReadBridgeServer

FOCUS = {"goal": "Find the project owner", "needles": ["Owner"]}
COLLECT = {"goal": "Find the project owner", "slots": [{"id": "owner", "question": "Who is the owner?"}]}
BOX = PdfLocation(2, (12.0, 20.0, 40.0, 48.0), "bottom_left", (600.0, 800.0))


class FixtureSource:
    fingerprint = "fixture:1:tuned"

    def __init__(self) -> None:
        self.opens: list[Path] = []

    def open(self, path: Path) -> PdfSnapshot:
        assert path == path.resolve()
        self.opens.append(path)
        owner = path.read_text().removeprefix("%PDF-").strip()
        return PdfSnapshot("schema.v1", (
            PdfUnit("#/texts/0", "Results", "heading", ("Results",)),
            PdfUnit("#/texts/1", f"Owner: {owner}", heading_path=("Results", "Owners"),
                    provenance=(BOX,), citation_uri="fixture://version/owner"),
            PdfUnit("#/tables/0", "| Year | Revenue |\n| --- | --- |\n| 2026 | 12 |",
                    "table", ("Results", "Finance"), (BOX,)),
            PdfUnit("#/texts/2", "Appendix has unrelated details.", heading_path=("Appendix",)),
        ), (PdfSection("#/texts/0", "Results"),))


@pytest.fixture
def pdf(tmp_path: Path) -> Path:
    path = tmp_path / "result.pdf"
    path.write_text("%PDF-Ada" + " " * 5000)
    return path


def test_public_injection_keeps_one_snapshot_through_all_read_paths(pdf: Path) -> None:
    source = FixtureSource()
    sro = SparseRead(SparseReadConfig(workspace=pdf.parent, pdf_source=source)).orchestrator
    preview = sro.preview(str(pdf))
    preview_dict = preview.to_dict()
    version = preview_dict["structure"]["parse_version"]
    assert preview_dict["structure"]["outline"] == [{"ref": "#/texts/0", "title": "Results", "level": 1}]
    target = {"artifact_id": preview.artifact_id}
    focus = sro.read(target, "focus", FOCUS).to_dict()
    block = next(block for block in focus["evidence"] if block["anchor"] == "#/texts/1")
    origin = block["source"]
    assert origin == preview_dict["samples"][1]["source"]
    assert origin["parse_version"] == version
    assert origin["heading_path"] == ["Results", "Owners"]
    assert origin["provenance"][0]["bbox"] == BOX.bbox

    collect = sro.read(target, "collect", COLLECT).to_dict()
    slot = collect["slot_digest"]["slots"][0]
    assert slot["candidate"] == "Ada" and slot["source"] == origin
    assert sro.read(target, "collect", COLLECT).slot_digest["guard"]

    raw = sro.raw(preview.raw_ref, selector="#/texts/1")
    assert raw["content"] == "Owner: Ada" and raw["source"] == origin
    assert sro.raw(f"raw:{preview.artifact_id}", range={"start": 0, "end": 1})["content"] == "#"
    assert source.opens == [pdf]


@pytest.mark.parametrize("change", ["bytes", "configuration"])
def test_refresh_invalidates_refs_and_ready_for_same_artifact(pdf: Path, change: str) -> None:
    source = FixtureSource()
    sro = SparseRead(workspace=pdf.parent, pdf_source=source).orchestrator
    preview = sro.preview(str(pdf))
    target = {"artifact_id": preview.artifact_id}
    context = {"goal": "selective_read"}
    assert sro.read(target, "collect", COLLECT, context).slot_digest["overall_status"] == "review_candidates"
    assert sro.current_episode().status == "open"
    if change == "bytes":
        before = pdf.stat()
        pdf.write_text("%PDF-Eve" + " " * 5000)
        os.utime(pdf, ns=(before.st_atime_ns, before.st_mtime_ns))
    else:
        source.fingerprint = "fixture:1:changed"
    assert "stale raw_ref" in sro.raw(preview.raw_ref)["error"]
    assert "stale PDF source" in sro.read(target, "collect", COLLECT, context).error
    assert sro.current_episode().status == "open"
    assert len(source.opens) == 1

    refreshed = sro.preview(str(pdf))
    assert refreshed.artifact_id == preview.artifact_id
    assert refreshed.raw_ref != preview.raw_ref
    assert refreshed.structure["parse_version"] != preview.structure["parse_version"]
    pack = sro.read(target, "collect", COLLECT, context)
    assert "guard" not in pack.slot_digest
    assert pack.slot_digest["slots"][0]["candidate"] == ("Eve" if change == "bytes" else "Ada")
    assert "stale raw_ref" in sro.raw(preview.raw_ref)["error"]
    assert len(source.opens) == 2


def test_structured_scope_and_atomic_table_evidence(pdf: Path, monkeypatch) -> None:
    sro = SparseRead(workspace=pdf.parent, pdf_source=FixtureSource()).orchestrator
    preview = sro.preview(str(pdf))
    target = {"artifact_id": preview.artifact_id}
    hint = {"goal": "Read the Results section", "scope": "expand", "needles": ["Results"]}
    pack = sro.read(target, "focus", hint)
    assert {block.anchor for block in pack.evidence} == {"#/texts/0", "#/texts/1", "#/tables/0"}
    table = pack.evidence[-1]
    assert table.source["kind"] == "table"
    assert table.text == sro.raw(preview.raw_ref, selector=table.anchor)["content"]
    assert "| 2026 | 12 |" in table.text
    slot = {"goal": "Revenue", "slots": [{"id": "revenue", "question": "What is the Revenue?"}]}
    collect = sro.read(target, "collect", slot)
    assert collect.slot_digest["slots"][0]["status"] == "candidate"
    assert collect.slot_digest["slots"][0]["source"]["ref"] == table.anchor
    assert collect.unresolved == []

    monkeypatch.setenv("SRO_FOCUS_BUDGET_CHARS", "200")
    bounded = sro.read(target, "focus", {"goal": "Find revenue", "needles": ["Revenue"]})
    assert all(block.anchor != table.anchor for block in bounded.evidence)
    assert bounded.unresolved == ["Revenue"]


def test_evicted_snapshot_reloads_only_if_version_matches(pdf: Path, monkeypatch) -> None:
    source = FixtureSource()
    sro = SparseRead(workspace=pdf.parent, pdf_source=source).orchestrator
    monkeypatch.setattr(sro.text_reader.pdf_cache, "_MAX_SNAPSHOTS", 1)
    first = sro.preview(str(pdf))
    other = pdf.with_name("other.pdf")
    other.write_text("%PDF-Eve" + " " * 5000)
    sro.preview(str(other))
    assert sro.raw(first.raw_ref, selector="#/texts/1")["content"] == "Owner: Ada"
    assert source.opens == [pdf, other, pdf]


def test_parse_failure_and_version_drift_do_not_publish_reference(pdf: Path) -> None:
    class ChangingSource(FixtureSource):
        def open(self, path: Path) -> PdfSnapshot:
            result = super().open(path)
            path.write_text("%PDF-Eve" + " " * 5000)
            return result

    sro = SparseRead(workspace=pdf.parent, pdf_source=ChangingSource()).orchestrator
    failed = sro.preview(str(pdf))
    assert not failed.raw_ref and "changed during parsing" in failed.error
    assert not sro.has_text_slot_digest(pdf)
    with pytest.raises(PdfSourceError, match="unique"):
        PdfSnapshot("v1", (PdfUnit("duplicate", "a"), PdfUnit("duplicate", "b")))


def test_bridge_manifest_is_metadata_only_and_cannot_be_reused_across_sessions(pdf: Path) -> None:
    source = FixtureSource()
    bridge = SparseReadBridgeServer(
        workspace=pdf.parent,
        classifier=lambda info, decision: {},
        policy=BridgePolicy(platform="pdf-contract", gate_key="gate", ready_guard="test"),
        pdf_source=source,
    )
    first = {"conversation_id": "first", "turn_id": "1"}
    second = {"conversation_id": "second", "turn_id": "1"}

    def call(method, context=first, **params):
        return bridge.handle({"method": method, "params": {**params, "context": context}})

    target = {"path": str(pdf)}
    manifest = call("source_manifest", target=target)
    assert not source.opens
    with pytest.raises(ValueError, match="manifest"):
        call("preview", second, target=target, manifest_token=manifest["manifest_token"])
    assert not source.opens
    manifest = call("source_manifest", target=target)
    preview = call("preview", target=target, manifest_token=manifest["manifest_token"],
                   episode_hint={"goal": "selective_read"})["preview_pack"]
    ref = preview["raw_ref"]
    assert ref and len(source.opens) == 1
    with pytest.raises(ValueError, match="unauthorized raw_ref"):
        call("source_manifest", second, raw_ref=ref)
    manifest = call("source_manifest", raw_ref=ref)
    raw = call("raw", raw_ref=ref, manifest_token=manifest["manifest_token"], selector="#/texts/1")["raw"]
    assert raw["content"] == "Owner: Ada" and len(source.opens) == 1


def test_evicted_ready_is_not_reused_if_parse_revision_differs(pdf: Path, monkeypatch) -> None:
    class RevisableSource(FixtureSource):
        revision = "v1"

        def open(self, path: Path) -> PdfSnapshot:
            return replace(super().open(path), version=self.revision)

    source = RevisableSource()
    sro = SparseRead(workspace=pdf.parent, pdf_source=source).orchestrator
    monkeypatch.setattr(sro.text_reader.pdf_cache, "_MAX_SNAPSHOTS", 1)
    first = sro.preview(str(pdf))
    target = {"artifact_id": first.artifact_id}
    assert sro.read(target, "collect", COLLECT).slot_digest["overall_status"] == "review_candidates"
    other = pdf.with_name("other.pdf")
    other.write_text("%PDF-Eve")
    sro.preview(str(other))
    source.revision = "v2"

    assert "stale PDF source" in sro.read(target, "collect", COLLECT).error
    assert not sro.has_text_slot_digest(pdf)
    assert "stale raw_ref" in sro.raw(first.raw_ref)["error"]
    assert sro.preview(str(pdf)).raw_ref != first.raw_ref


def test_native_source_keeps_poppler_layout_and_fallback_contract(pdf: Path, monkeypatch) -> None:
    source = NativePdfSource()

    def poppler(argv, **kwargs):
        assert argv == ["pdftotext", "-layout", "-enc", "UTF-8", str(pdf), "-"]
        assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
        return CompletedProcess(argv, 0, "RESULTS SUMMARY\n\nOwner: ‘Ada’.\fMore text.", "")

    monkeypatch.setattr("sparseread.core.readers.native_pdf.subprocess.run", poppler)
    snapshot = source.open(pdf)
    assert snapshot.outline[0].title == "p1 RESULTS SUMMARY"
    assert [unit.ref for unit in snapshot.units] == ["p1:L1-L1", "p1:L3-L3", "p2:L1-L1"]
    assert snapshot.units[1].text == "Owner: ‘Ada’."

    def missing(*_args, **_kwargs):
        raise FileNotFoundError

    monkeypatch.setattr("sparseread.core.readers.native_pdf.subprocess.run", missing)
    monkeypatch.setattr(NativePdfSource, "_pages_with_pymupdf", staticmethod(lambda _path: ["Fallback text."]))
    assert source.open(pdf).units[0].text == "Fallback text."

    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 1, "", "bad PDF"),
    )
    with pytest.raises(PdfSourceError, match="bad PDF"):
        source.open(pdf)


@pytest.mark.parametrize("stdout", [None, "", " \f\n\f"])
def test_native_source_empty_extraction_surfaces_a_reader_error(pdf: Path, monkeypatch, stdout) -> None:
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, stdout, ""),
    )
    sro = SparseRead(workspace=pdf.parent).orchestrator
    preview = sro.preview(str(pdf))
    assert not preview.raw_ref
    assert preview.error and "0 text units" not in preview.error
    pack = sro.read({"path": str(pdf)}, "collect", COLLECT)
    assert pack.error and pack.slot_digest is None


@pytest.mark.parametrize("text", [
    "The checklist mentions Clause 1715.",
    "Revision history\n\nClause 17 – Table Updated.",
    "Clause 17 – Table Updated.",
    "Table of contents\n\nClause 17 ................. 7",
    "Clause 17\nparts inserted into the housing after",
    "Clause 17 may also apply to related equipment.",
    "Clause 17 requires annual filter inspection.",
    "Clause 17 requires " + "a long documented inspection, " * 30 + "and a signature.",
])
def test_pdf_collect_keeps_weak_passages_open_for_verification(pdf: Path, monkeypatch, text) -> None:
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, text, ""),
    )
    sro = SparseRead(workspace=pdf.parent).orchestrator
    preview = sro.preview(str(pdf))
    hint = {"goal": "Get Clause 17", "slots": [
        {"id": "fee", "question": "What fee does Clause 17 charge?", "aliases": ["Clause 17"]},
    ]}

    pack = sro.read({"artifact_id": preview.artifact_id}, "collect", hint, {"goal": "selective_read"})
    slot = pack.slot_digest["slots"][0]
    assert pack.slot_digest["overall_status"] == "review_candidates"
    assert slot["status"] == "candidate" and "confidence" not in slot
    assert slot["verify_ref"].endswith(slot["anchor"])
    assert "sro_raw" in pack.slot_digest["readiness"]
    assert sro.current_episode().status == "open"
    raw = sro.raw(preview.raw_ref, selector=slot["anchor"])["content"]
    assert pack.slot_digest["source_excerpts"][slot["anchor"]]["text"] in raw


def test_pdf_collect_preserves_interleaved_columns_for_raw_verification(pdf: Path, monkeypatch) -> None:
    table = (
        "Class    Clause 17                                  Examples\n"
        "B        Operators must record the inspection       • Restart after approval\n"
        "         before returning equipment to service.      • Submit the signed form."
    )
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, table, ""),
    )
    sro = SparseRead(workspace=pdf.parent).orchestrator
    preview = sro.preview(str(pdf))
    pack = sro.read({"artifact_id": preview.artifact_id}, "collect", {
        "goal": "Find Clause 17", "slots": [
            {"id": "clause", "question": "What does Clause 17 require?", "aliases": ["Clause 17"]},
        ],
    })
    assert pack.slot_digest["overall_status"] == "review_candidates"
    slot = pack.slot_digest["slots"][0]
    assert slot["status"] == "candidate" and slot["candidate"] == ""
    excerpt = pack.slot_digest["source_excerpts"][slot["anchor"]]
    assert excerpt["format"] == "tab_separated_columns" and not excerpt["truncated"]
    assert " ".join(excerpt["text"].split()) == " ".join(table.split())
    assert sro.raw(preview.raw_ref, selector=slot["anchor"])["content"] == table


def test_pdf_collect_includes_named_table_and_its_continuation(pdf: Path, monkeypatch) -> None:
    heading = "Clause 17 – Equipment inspection"
    prose = "Clause 17 explains annual inspection requirements for operators."
    table = (
        f"{'Class   Clause 17':64}Examples\n"
        f"{'A       Operators first document the inspection.':64}Standard installations\n\n"
        f"{'B       Temporary installations require approval.':64}Limited operations\n"
        f"{'C       Emergency operation expires after a day.':64}Emergency situations"
    )
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, f"{heading}\n\n{prose}\n\n{table}", ""),
    )
    sro = SparseRead(workspace=pdf.parent).orchestrator
    preview = sro.preview(str(pdf))
    pack = sro.read({"artifact_id": preview.artifact_id}, "collect", {
        "goal": "Find Clause 17", "slots": [
            {"id": "clause", "question": "What does Clause 17 require?", "aliases": ["Clause 17"]},
        ],
    })
    digest = pack.slot_digest
    slot = digest["slots"][0]
    excerpts = digest["source_excerpts"]
    assert digest["overall_status"] == "review_candidates"
    assert excerpts[slot["anchor"]]["text"] == prose
    intro, named, continuation = slot["context_anchors"]
    assert excerpts[intro]["text"] == heading
    assert "document the inspection" in excerpts[named]["text"]
    assert "expires after a day" in excerpts[continuation]["text"]
    for anchor in (named, continuation):
        content = sro.raw(preview.raw_ref, selector=anchor)["content"]
        assert excerpts[anchor]["format"] == "tab_separated_columns"
        assert content and " ".join(excerpts[anchor]["text"].split()) == " ".join(content.split())


def test_pdf_collect_keeps_competing_sources_and_budget_on_reuse(pdf: Path, monkeypatch) -> None:
    first = "Clause 17 applies an inspection fee of 40 credits for installations commissioned before January. "
    second = "Clause 17 applies an inspection fee of 25 credits for installations commissioned from January onward."
    pages = first + "Operators document installation dates at commissioning. " * 10 + "\f" + second
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, pages, ""),
    )
    monkeypatch.setenv("SRO_COLLECT_BUDGET_CHARS", "200")
    sro = SparseRead(workspace=pdf.parent).orchestrator
    preview = sro.preview(str(pdf))
    target = {"artifact_id": preview.artifact_id}
    hint = {"goal": "Find the inspection fee", "slots": [
        {"id": "fee", "question": "What inspection fee applies under Clause 17?", "aliases": ["Clause 17"]},
        {"id": "cost", "question": "What inspection fee applies under Clause 17?", "aliases": ["Clause 17"]},
    ]}

    pack = sro.read(target, "collect", hint)
    excerpts = pack.slot_digest["source_excerpts"]
    slot, duplicate = pack.slot_digest["slots"]
    assert slot["anchor"] == duplicate["anchor"]
    assert {ref.split(":")[0] for ref in [slot["anchor"], slot["alternative_anchor"]]} == {"p1", "p2"}
    assert sum(len(item["text"]) for item in excerpts.values()) <= 200
    assert all(
        item["text"] in sro.raw(preview.raw_ref, selector=ref)["content"]
        for ref, item in excerpts.items()
    )
    reused = sro.read(target, "collect", hint)
    assert reused.slot_digest["guard"]
    assert reused.slot_digest["source_excerpts"] == excerpts


@pytest.mark.parametrize("aliases", [[], ["software", "Clause 17 software", "Clause 17"]])
def test_pdf_collect_prefers_the_requested_numbered_label_to_generic_aliases(pdf: Path, monkeypatch, aliases) -> None:
    pages = (
        "Software inspection and monitoring of software are mentioned in the context of Clause 1715.\f"
        "Clause 17 requires operators to check filters annually."
    )
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, pages, ""),
    )
    sro = SparseRead(workspace=pdf.parent).orchestrator
    pack = sro.read({"path": str(pdf)}, "collect", {
        "goal": "Find the inspection requirement",
        "slots": [{"id": "inspection", "question": "What software inspection does Clause 17 require?",
                   "aliases": aliases}],
    })
    slot = pack.slot_digest["slots"][0]
    assert slot["anchor"].startswith("p2:") and slot["status"] == "candidate"
    assert "alternative_anchor" not in slot


@pytest.mark.parametrize("continued,examples", [(True, False), (False, False), (True, True)])
def test_pdf_collect_follows_aligned_rows_under_the_same_running_heading(
    pdf: Path, monkeypatch, continued, examples,
) -> None:
    running = "OPERATIONS MANUAL"
    next_heading = running if continued else "UNRELATED SCHEDULE"
    first = (
        f"{running}\n\n"
        "Clause 17 governs inspections and monitoring of equipment.\n\n"
        f"{'Class   Clause 17':70}Examples\n"
        f"{'  A      Record all routine inspections.':70}Routine service"
    )
    second = (
        f"{next_heading}\n\n"
        f"{'  B      Monitor vital equipment each day.':70}Critical installations\n"
        f"{'         Log any interruption.':70}Response checklists\n\n"
        f"{'  C      All other equipment needs an annual check.':70}Other installations\n"
        f"{'         Keep the record.':70}Routine records"
    )
    monkeypatch.setattr(
        "sparseread.core.readers.native_pdf.subprocess.run",
        lambda argv, **_kwargs: CompletedProcess(argv, 0, f"{first}\f{second}", ""),
    )
    sro = SparseRead(workspace=pdf.parent).orchestrator
    question = "What equipment does Clause 17 require monitoring?"
    if examples:
        question += " Include the examples."
    pack = sro.read({"path": str(pdf)}, "collect", {
        "goal": "Find requirements for vital and other equipment",
        "slots": [{"id": "inspection", "question": question, "aliases": ["Clause 17"]}],
    })
    excerpts = pack.slot_digest["source_excerpts"]
    refs = pack.slot_digest["slots"][0].get("continuation_anchors", [])
    if continued:
        assert len(refs) == 2
        texts = [excerpts[ref]["text"] for ref in refs]
        assert "Monitor vital equipment each day." in texts[0]
        assert "All other equipment needs an annual check." in texts[1]
        if examples:
            assert all(excerpts[ref].get("format") != "selected_columns" for ref in refs)
            assert "Critical installations" in texts[0]
        else:
            assert all(excerpts[ref]["format"] == "selected_columns" for ref in refs)
        raw = sro.raw(pack.next_action["raw_ref"], selector=refs[0])["content"]
        assert raw.startswith("  B") and "Critical installations" in raw
    else:
        assert not refs and all(ref.startswith("p1:") for ref in excerpts)
