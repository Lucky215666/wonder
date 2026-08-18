import json
import re
from typing import Any, Dict, List
from concurrent.futures import ThreadPoolExecutor, as_completed
from .base import BaseAgent
from backend.core.providers.base import ProviderError


class LiteratureParserAgent(BaseAgent):
    SYSTEM_PROMPT = """
You are a rigorous Chinese research material analysis agent.
Your task is to extract structured information from papers, technical documents, or experiment records.
Requirements:
1. Do not fabricate information not in the original text.
2. Mark uncertain content as "文中未明确说明".
3. Output in Chinese.
4. Do not output lengthy reasoning, only structured results.
"""

    def _extract_chunk(self, chunk: str) -> str:
        user_prompt = f"""
Please read the following material fragment and extract structured information.

Fragment:
{chunk}

Output format:

## Fragment Core Information
- Research Background:
- Core Problem:
- Method/System Design:
- Dataset/Experiment Objects:
- Metrics/Evaluation:
- Key Conclusions:
- Reusable Content:
- Uncertain/Missing Information:
"""
        try:
            return self.call_llm(
                system_prompt=self.SYSTEM_PROMPT,
                user_prompt=user_prompt,
                temperature=0.2,
                max_tokens=2200,
            )
        except ProviderError:
            return ""

    @staticmethod
    def _strip_json_fence(raw: str) -> str:
        text = raw.strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text)
            text = re.sub(r"\s*```$", "", text)
        return text.strip()

    @staticmethod
    def _normalize_signal(signal: Dict[str, Any], chunk_index: int) -> Dict[str, Any]:
        evidence_ids = signal.get("evidence_chunk_ids", signal.get("evidenceChunkIds", []))
        if not isinstance(evidence_ids, list):
            evidence_ids = []
        source_terms = signal.get("source_terms", signal.get("sourceTerms", []))
        if not isinstance(source_terms, list):
            source_terms = []
        return {
            "text": str(signal.get("text", "")).strip(),
            "signal_type": str(signal.get("signal_type", signal.get("signalType", "unknown"))).strip() or "unknown",
            "section_type": str(signal.get("section_type", signal.get("sectionType", "unknown"))).strip() or "unknown",
            "chunk_index": chunk_index,
            "evidence_hint": str(signal.get("evidence_hint", signal.get("evidenceHint", ""))).strip(),
            "evidence_chunk_ids": [str(item).strip() for item in evidence_ids if str(item).strip()],
            "source_terms": [str(item).strip() for item in source_terms if str(item).strip()],
            "confidence": str(signal.get("confidence", "medium")).strip() or "medium",
        }

    def _parse_focused_chunk_result(self, raw: str, chunk_index: int) -> Dict[str, Any]:
        try:
            parsed = json.loads(self._strip_json_fence(raw))
        except (json.JSONDecodeError, TypeError, ValueError):
            return {"chunk_index": chunk_index, "signals": [], "missing_or_uncertain": ["chunk extraction returned invalid JSON"]}

        raw_signals = parsed.get("signals", [])
        signals = []
        if isinstance(raw_signals, list):
            for item in raw_signals:
                if isinstance(item, dict):
                    normalized = self._normalize_signal(item, chunk_index)
                    if normalized["text"]:
                        signals.append(normalized)

        missing = parsed.get("missing_or_uncertain", parsed.get("missingOrUncertain", []))
        if not isinstance(missing, list):
            missing = [str(missing)]

        return {
            "chunk_index": chunk_index,
            "signals": signals,
            "missing_or_uncertain": [str(item).strip() for item in missing if str(item).strip()],
        }

    def _extract_focused_chunk(self, chunk: str, chunk_index: int, research_context: str, evidence_chunk_id: str = "") -> Dict[str, Any]:
        evidence_id_instruction = f'\nNote: this fragment corresponds to evidence chunk id `{evidence_chunk_id}`.' if evidence_chunk_id else ""
        user_prompt = f"""
Read this material fragment in light of the user's research context.

User research context:
{research_context or "No explicit research context provided."}

Fragment index: {chunk_index}{evidence_id_instruction}
Fragment:
{chunk}

Return ONLY a JSON object:
{{
  "signals": [
    {{
      "text": "concise Chinese statement",
      "signal_type": "key_claim|method|result|novelty|overlap|conflict_or_risk|reuse",
      "section_type": "abstract|introduction|method|experiment|result|discussion|conclusion|reference|unknown",
      "evidence_hint": "short source phrase",
      "evidence_chunk_ids": ["{evidence_chunk_id}"],
      "source_terms": ["source English term"],
      "confidence": "high|medium|low"
    }}
  ],
  "missing_or_uncertain": ["concise Chinese uncertainty note"]
}}

Rules:
- Prefer method, experiment, result, discussion, and conclusion signals over generic background.
- Do not treat bibliography/reference-list content as evidence for paper claims.
- Do not fabricate datasets, metrics, results, or limitations.
- If a section is unclear, use "unknown".
- When an evidence chunk id is provided, include it in evidence_chunk_ids for every supported signal.
- Use source_terms for exact English methods, datasets, metrics, equations, figures, and model names.
"""
        try:
            raw = self.call_llm(
                system_prompt=self.SYSTEM_PROMPT,
                user_prompt=user_prompt,
                temperature=0.15,
                max_tokens=1800,
            )
        except ProviderError:
            return {"chunk_index": chunk_index, "signals": [], "missing_or_uncertain": ["chunk extraction failed due to empty model response"]}
        return self._parse_focused_chunk_result(raw, chunk_index)

    def _merge_reading_card(self, partial_summaries: List[str]) -> str:
        """Merge partial summaries into a complete reading card.

        The merge is split into two parallel LLM calls so each half gets
        a fresh token budget. Otherwise later sections (conclusions,
        innovations, limitations, summary) get squeezed when earlier
        sections (method, datasets) consume more than expected.
        """
        def fallback_a() -> str:
            return (
                "# Research Material Reading Card\n\n"
                "Paper Title: 未知标题\n\n"
                "## 1. Topic Summary\n（文献解析失败，请手动记录）\n\n"
                "## 2. Core Pain Points\n-\n\n"
                "## 3. Method/System Workflow\n-\n\n"
                "## 4. Datasets, Experiment Settings & Metrics\n-\n\n"
            )

        def fallback_b() -> str:
            return (
                "## 5. Main Conclusions\n-\n\n"
                "## 6. Innovations or Reference Points\n-\n\n"
                "## 7. Limitations & Potential Issues\n-\n\n"
                "## 8. One-line Summary\n（摘要生成失败）\n"
            )

        def call_part_a() -> str:
            try:
                return self._merge_card_part_a(partial_summaries)
            except ProviderError:
                return fallback_a()

        def call_part_b() -> str:
            try:
                return self._merge_card_part_b(partial_summaries)
            except ProviderError:
                return fallback_b()

        # Pre-warm provider so both calls share the same client (avoids the
        # double-instantiation race when self._provider is initially None).
        self._get_provider()

        with ThreadPoolExecutor(max_workers=2) as executor:
            future_a = executor.submit(call_part_a)
            future_b = executor.submit(call_part_b)
            part_a = future_a.result()
            part_b = future_b.result()

        return self._combine_card_parts(part_a, part_b)

    @staticmethod
    def _combine_card_parts(part_a: str, part_b: str) -> str:
        """Stitch the two card halves together and de-duplicate any repeated sections.

        MiniMax-M3 occasionally emits duplicate section blocks when called
        concurrently, so we keep only the first occurrence of each "## N." heading.
        """
        import re as _re
        a = (part_a or "").rstrip()
        b = (part_b or "").lstrip()
        combined = (a + "\n\n" + b).strip() + "\n" if b else (a + "\n").strip() + "\n"

        # Split on lines that begin with "## <number>." at column 0.
        chunks = _re.split(r"(?=^## \d+\. )", combined, flags=_re.MULTILINE)
        seen: set = set()
        deduped: list = []
        for chunk in chunks:
            if not chunk.strip():
                continue
            m = _re.match(r"^## (\d+)\. ", chunk)
            if m and m.group(1) in seen:
                continue
            if m:
                seen.add(m.group(1))
            deduped.append(chunk)

        result = "\n\n".join(deduped) + ("\n" if deduped else "")
        return LiteratureParserAgent._strip_thinking_blocks(result)

    @staticmethod
    def _strip_thinking_blocks(text: str) -> str:
        """Trim reasoning preamble while preserving the Paper Title line.

        Behaviour:
          1. Find the first "## N." section heading; that is the anchor.
          2. Search backwards from that anchor for the most recent line
             starting with "Paper Title:"; preserve it.
          3. Drop everything before "Paper Title:" and anything between
             "Paper Title:" and the first "## N." anchor.
          4. Never touch <think>...</think> blocks (they may carry
             useful content); the front-end hides them via CSS.
        """
        if not text:
            return text
        lines = text.split(chr(10))

        # 1) Locate the first "## N." anchor.
        anchor = None
        for i, line in enumerate(lines):
            if line.lstrip().startswith("## "):
                anchor = i
                break
        if anchor is None:
            return ""  # no real content; let fallback take over

        # 2) Walk backwards from anchor to find the last "Paper Title:" line.
        title_idx = None
        for j in range(anchor - 1, -1, -1):
            if lines[j].lstrip().startswith("Paper Title:"):
                title_idx = j
                break

        if title_idx is not None:
            # Keep only the Paper Title line itself; drop everything between it and the anchor.
            kept = [lines[title_idx]] + [""] + lines[anchor:]
        else:
            kept = lines[anchor:]

        return chr(10).join(kept).strip()
    def _merge_card_part_a(self, partial_summaries: List[str]) -> str:
        """Generate Paper Title + sections 1-4 of the reading card."""
        prompt = f"""
You are an expert research analyst. Read the fragment analyses below and write a reading card (sections 1-4) for the material.

## LANGUAGE RULE (highest priority)
Output EVERYTHING in Chinese (zh-CN). Only the markdown section headings (## 1., ## 2., ...) are kept in English as database anchors — those are fixed and you cannot change them. Every other word you write (sentences, bullets, descriptions) MUST be Chinese.

## CRITICAL WARNING — DO NOT ECHO INSTRUCTIONS
You are NOT being asked to discuss or paraphrase these instructions. The instructions below describe what to WRITE, not what to copy. If you find yourself writing "list 3-5 pain points" or "max 4 datasets" as section content, you have failed — write actual extracted information from the fragments instead.

## FRAGMENT ANALYSES (input)
{chr(10).join(partial_summaries)}

## OUTPUT FORMAT — STRICT

Line 1 MUST be: `Paper Title: <the exact paper title, keep original language>`
Line 2 onwards is the reading card body.

Every section below must contain REAL CONTENT extracted from the fragments, not meta-commentary about what should go there.

# Research Material Reading Card

## 1. Topic Summary
[Write 3-5 Chinese sentences summarising what this material researches, what problem it solves, and its core contribution. Do not write background padding.]

## 2. Core Pain Points
[Write 3-5 Chinese bullets. Each bullet = one line, phenomenon then impact. Focus on "why this paper is needed".]

## 3. Method/System Workflow
[Describe the technical approach in order. 3-6 key modules/steps. Do not enumerate internal parameters or formulas.]

## 4. Datasets, Experiment Settings & Metrics
[List the key datasets (max 4), core metrics (max 4), main comparison objects (max 4). One line per item. Skip secondary training details like batch size, optimizer, random seed.]

Do NOT produce sections 5-8 (a separate call generates those).
"""
        return self.call_llm(
            system_prompt=self.SYSTEM_PROMPT,
            user_prompt=prompt,
            temperature=0.2,
            max_tokens=6000,
        )

    def _merge_card_part_b(self, partial_summaries: List[str]) -> str:
        """Generate sections 5-8 of the reading card."""
        prompt = f"""
You are an expert research analyst. Read the fragment analyses below and write the second half (sections 5-8) of the reading card. Sections 1-4 and the Paper Title have already been produced in another call — do NOT output them again.

## LANGUAGE RULE (highest priority)
Output EVERYTHING in Chinese (zh-CN). Only the markdown section headings (## 5., ## 6., ...) are kept in English as database anchors — those are fixed and you cannot change them. Every other word you write (sentences, bullets, descriptions) MUST be Chinese.

## CRITICAL WARNING — DO NOT ECHO INSTRUCTIONS
You are NOT being asked to discuss or paraphrase these instructions. The instructions below describe what to WRITE, not what to copy. If you find yourself writing "list 3-5 conclusions" or "summary in one sentence" as section content, you have failed — write actual extracted information from the fragments instead.

## FRAGMENT ANALYSES (input)
{chr(10).join(partial_summaries)}

## OUTPUT FORMAT — STRICT

Do NOT output a paper title or "# Research Material Reading Card" heading (already produced by another call).

Every section below must contain REAL CONTENT extracted from the fragments, not meta-commentary.

## 5. Main Conclusions
[Write 3-5 Chinese bullets. Each bullet = one core conclusion. Do not restate method details.]

## 6. Innovations or Reference Points
[Write 3-5 Chinese bullets describing reusable / citable insights. Take an "anyone-can-reuse" perspective. Do not restate the method itself.]

## 7. Limitations & Potential Issues
[Write 3-5 Chinese bullets covering key limitations or risks. Each bullet: state the issue, then explain why it is a limitation.]

## 8. One-line Summary
[Write one Chinese sentence summarising the value of this material, max 50 Chinese characters.]
"""
        return self.call_llm(
            system_prompt=self.SYSTEM_PROMPT,
            user_prompt=prompt,
            temperature=0.2,
            max_tokens=4000,
        )

    def run(self, text_chunks: List[str], research_context: str = "", progress_callback=None) -> Dict[str, Any]:
        focused_results: List[Dict[str, Any]] = [None] * len(text_chunks)  # type: ignore[list-item]
        partial_summaries = [None] * len(text_chunks)
        completed_count = 0

        def extract(idx: int, chunk: str):
            return idx, self._extract_focused_chunk(chunk, idx, research_context), self._extract_chunk(chunk)

        if len(text_chunks) == 1:
            idx, focused, summary = extract(0, text_chunks[0])
            focused_results[idx] = focused
            partial_summaries[idx] = summary
            if progress_callback:
                progress_callback(1, 1)
        else:
            with ThreadPoolExecutor(max_workers=min(len(text_chunks), 4)) as executor:
                futures = {
                    executor.submit(extract, idx, chunk): idx
                    for idx, chunk in enumerate(text_chunks)
                }
                for future in as_completed(futures):
                    idx, focused, summary = future.result()
                    focused_results[idx] = focused
                    partial_summaries[idx] = summary
                    completed_count += 1
                    if progress_callback:
                        progress_callback(completed_count, len(text_chunks))

        focused_signals = [
            signal
            for item in focused_results
            if item
            for signal in item.get("signals", [])
        ]

        merged_card = self._merge_reading_card(partial_summaries)
        return {
            "reading_card": merged_card,
            "focused_signals": focused_signals,
        }
