"""Choose bounded evidence for the questions behind a direction overview."""
from __future__ import annotations

import re
from collections import Counter

from ..papers.paper_data import base_id
from .overview_tables import Comparison, page_parts

_PAGE = re.compile(r"(?m)^\[第 (\d+) 页\]\s*")
_WORD = re.compile(r"[a-z][a-z0-9+_-]{2,}|\d+[bmk]\b", re.I)
_STOP = frozenset("the and with for from how are what does why can this that which using into".split())
_METHOD = re.compile(
    r"\b(?:train(?:ed|ing)?|fine[- ]?tun\w*|supervis\w*|objective|loss|simulat\w*|"
    r"reproject\w*|metadata|ablations?|baselines?|hyperparameters?|generaliz\w*|limitations?)\b"
    r"|训练|监督|微调|消融|损失|局限|泛化", re.I)
_RESULT = re.compile(r"\b(?:improv\w*|outperform\w*|gain\w*|accuracy|achiev\w*|score\w*)\b|提升|准确率", re.I)
_PROTOCOL = re.compile(
    r"\b(?:full[- ]parameter|parameter[- ]efficient|LoRA|QLoRA|SFT|zero[- ]shot|few[- ]shot|"
    r"train(?:ed|ing)? (?:with|on|using)|fine[- ]?tun\w* (?:on|with|using))\b|全参|零样本|少样本", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|(?<=[。！？])\s*|\n\s*\n")
_BACK_MATTER = re.compile(r"(?im)^\s*(?:\d+\.?\s+)?(?:references|bibliography|参考文献)\s*$")
_APPENDIX = re.compile(r"(?m)^[ \t]*(?:(?i:appendix\b|supplementary material)|[A-Z]\.?[ \t]*\n[A-Z]|附录)")


def reading_goals(rows, sources, questions):
    """Only the editor's selected IDs may supply hints, never claims."""
    if not isinstance(rows, list):
        return
    by_id = {s["arxiv_id"]: s for s in sources}
    for row in rows[:16]:
        if not isinstance(row, dict) or not isinstance(row.get("arxiv_id"), str):
            continue
        source = by_id.get(row["arxiv_id"])
        if source is None:
            continue
        question = row.get("question")
        number = row.get("question_number")
        if type(number) is int and 1 <= number <= len(questions):
            question = questions[number - 1]
        if isinstance(question, str) and question.strip():
            source["question"] = question.strip()[:220]
        terms = row.get("terms")
        if isinstance(terms, list):
            source["terms"] = [t.strip()[:60] for t in terms[:6] if isinstance(t, str) and t.strip()]


def _blocks(text, width, table_limit, terms, *, protocol_scales=()):
    # Keep the physical page with each passage. A later appendix may follow references.
    pieces = _PAGE.split(text)
    bibliography = False
    for i in range(0, len(pieces), 2):
        label = f"[第 {pieces[i - 1]} 页] " if i else ""
        page = pieces[i]
        if bibliography:
            appendix = _APPENDIX.search(page)
            if not appendix:
                continue
            bibliography = False
            page = page[appendix.start():]
        refs = _BACK_MATTER.search(page)
        if refs:
            appendix = _APPENDIX.search(page, refs.end())
            bibliography = not appendix
            page = page[:refs.start()] + ("\n\n" + page[appendix.start():] if appendix else "")
        for part in page_parts(page):
            if isinstance(part, Comparison):
                block = part.excerpt(table_limit - len(label), terms, protocol_scales=protocol_scales)
                if block:
                    yield label, block, True
                continue
            for sentence in _SENTENCE.split(part):
                sentence = sentence.strip()
                while len(sentence) > width:
                    cut = max(sentence.rfind(" ", 0, width), sentence.rfind("\n", 0, width))
                    if cut < width // 2:
                        cut = width
                    yield label, sentence[:cut], False
                    sentence = sentence[cut:].strip()
                if sentence:
                    yield label, sentence, False


_SCALE = re.compile(r"(?<![0-9.])\d+(?:\.\d+)?[bm](?![a-z0-9])", re.I)
_ADAPTATION = re.compile(r"\b(?:q?lora|full[- ](?:parameter|fine[- ]?tuning)|parameter[- ]efficient|sft)\b",
                         re.I | re.ASCII)


def _protocol_scales(text):
    """A training sentence can identify the sizes behind rows on a different page."""
    sizes = set()
    for sentence in _SENTENCE.split(text):
        if len(sentence) > 900:
            continue
        for match in _ADAPTATION.finditer(sentence):
            nearest = min(_SCALE.finditer(sentence), key=lambda m: abs(m.start() - match.start()), default=None)
            if nearest and abs(nearest.start() - match.start()) <= 100:
                sizes.add(nearest[0].casefold())
    return sizes


def _excerpt(text, budget, focus, keywords, passages=(), *, scales=()):
    if not text or len(text) <= budget:
        return text
    width = max(160, min(1200, budget // max(1, len(passages)) - 32))
    # Explicit table lookups may need a wider comparison than the first pass.
    table_limit = max(1, budget * (4 if passages else 3) // 5)
    trained = _protocol_scales(text)
    blocks = list(_blocks(text, width, table_limit, set(passages) | keywords, protocol_scales=trained))
    if not blocks:
        return ""
    scores = []
    matches = []
    requested = set(passages)
    tables = set()
    for index, (_, block, is_table) in enumerate(blocks):
        normalized = " ".join(block.casefold().split())
        words = set(_WORD.findall(normalized))
        hits = focus.intersection(words)
        score = 2 * len(hits) + 14 * sum(term in words if _WORD.fullmatch(term) else term in normalized
                                         for term in keywords)
        score += 7 * min(3, len(_METHOD.findall(block))) + 4 * bool(_RESULT.search(block))
        if not is_table and _PROTOCOL.search(block):
            score += 22
        if not is_table and _ADAPTATION.search(block) and _SCALE.search(block):
            score += 95
        # A model name such as Family-VL-8B is a single token. A query for
        # 8B must also surface paired scores in appendix prose, not just rows.
        if scales and scales.intersection(_SCALE.findall(normalized)):
            score += 15
            if not is_table and len(re.findall(r"\d+\.\d+%", normalized)) >= 2:
                score += 80
        if is_table:
            tables.add(index)
            # Reserve the actual scored comparison, even when an ablation of
            # the data generator happens to name the exact requested size.
            if re.search(r"\b(?:ours|baseline|original vs|fine-tuned)\b", normalized):
                if trained.intersection(_SCALE.findall(normalized)):
                    score += 105
                if re.search(r"[Δ∆]|overall|average|benchmark", normalized):
                    score += 35
            score += 20 + 15 * bool(re.search(r"\b(?:ours|baseline|base model|fine-tuned)\b", normalized))
            # Prefer measured comparisons to inventories of datasets or methods.
            score += min(25, len(re.findall(r"\d+\.\d+", block)) // 3)
        if re.search(r"\d+\.\d+|[0-9]%|\b\d+[BM]\b", block):
            score += 2
        matched = {p for p in requested if p in normalized
                   and (is_table or not re.fullmatch(r"(?:table|表)\s*(?:[a-z]\.?)?\d+(?:\.\d+)*[.:：]?", p))}
        if matched:
            score += 1000
            requested.difference_update(matched)
        scores.append(score)
        matches.append(hits)
    # Prefer rarer topic terms over words repeated throughout the document.
    counts = Counter(term for hits in matches for term in hits)
    for index, hits in enumerate(matches):
        scores[index] += sum(4 / counts[term] for term in hits)
    order = sorted(range(len(blocks)), key=lambda i: scores[i], reverse=True)
    # Keep requested passages first, then reserve room for both tables and prose.
    # When a follow-up asks for an appendix table, keep room for the main
    # comparison as well, without dropping the protocol entirely.
    requested_table = any(scores[i] >= 1000 for i in tables)
    allowance = budget * (4 if requested_table else 3) // 5
    priority = set()
    for i in order:
        if i in tables:
            size = len(blocks[i][0]) + len(blocks[i][1]) + (5 if priority else 0)
            if size <= allowance or scores[i] >= 1000:
                priority.add(i)
                allowance -= size
    order.sort(key=lambda i: (scores[i] < 1000, i in tables and i not in priority, i not in priority))
    picked = {}
    remaining = budget
    seen = set()
    for index in order:
        label, block, _ = blocks[index]
        size = len(label) + len(block) + (5 if picked else 0)
        if block in seen or size > remaining:
            continue
        seen.add(block)
        picked[index] = label + block
        remaining -= size
    return "\n[…]\n".join(picked[i] for i in sorted(picked))


def _text_limits(sources, budget, references=()):
    """Weighted shares, returning unused space from short documents to the pool."""
    lengths = [len(source.get("text") or "") for source in sources]
    coverage = Counter(s.get("question") for s in sources if s.get("text") and s.get("question"))
    weights = []
    for i, source in enumerate(sources):
        # Keep a floor for secondary work. A requested experiment or sole
        # original on a question can matter more than the editor's ranking.
        weight = 4 + (2 if i < 3 else int(i < 5))
        weight += 2 * (source.get("arxiv_id") in references)
        weight += 2 * bool(source.get("passages"))
        weight += 2 * (coverage[source.get("question")] == 1)
        weights.append(weight)
    total = sum(weights)
    limits = [0] * len(lengths)
    for index in sorted(range(len(lengths)), key=lambda i: lengths[i] / weights[i]):
        limits[index] = min(lengths[index], budget * weights[index] // total)
        budget -= limits[index]
        total -= weights[index]
    return limits


def writing_evidence(sources, questions, snapshot, *, text_budget):
    """Keep abstract and original budgets independent, even when many PDFs are available."""
    topic = " ".join([str(snapshot.get("description", "")), *questions, *snapshot.get("keywords", [])])
    for condition in snapshot.get("conditions", []):
        if condition.get("kind") == "topic":
            topic += " " + " ".join(str(a) for a in (condition.get("aliases") or [])[:6])
    # Key papers and user references get room for both method and result sentences.
    references = {base_id(aid) for aid in snapshot.get("reference_ids", [])}
    priority = set(_WORD.findall(str(snapshot.get("description", "")).casefold())) - _STOP
    scales = set(_SCALE.findall(str(snapshot.get("description", "")).casefold()))
    weights = [3 if i < 5 or s.get("arxiv_id") in references else 2 for i, s in enumerate(sources)]
    limits = _text_limits(sources, text_budget, references)
    result = []
    for number, source in enumerate(sources, 1):
        item = {"number": number, **source}
        passages = item.pop("passages", [])
        keywords = {t.casefold() for t in item.pop("terms", [])}
        focus = set(_WORD.findall((topic + " " + item.get("question", "")).casefold())) - _STOP
        abstract_cap = min(1000, 7000 * weights[number - 1] // sum(weights))
        item["abstract"] = _excerpt(item.get("abstract", ""), abstract_cap, focus, keywords)
        item["text"] = _excerpt(item.get("text", ""), limits[number - 1], focus, keywords | priority, passages, scales=scales)
        result.append(item)
    return result


def comparison_groups(questions, evidence):
    """Group actual source numbers under their question after any reselection."""
    groups = {q: [] for q in questions}
    for item in evidence:
        if item.get("question"):
            groups.setdefault(item["question"], []).append(item["number"])
    return [{"问题": question, "候选文献编号": numbers} for question, numbers in groups.items()]


def writing_topic(snapshot):
    """Preserve preferences and exclusions without repeating every search alias as a condition."""
    grouped = {}
    for condition in snapshot["conditions"]:
        terms = grouped.setdefault(condition["kind"], {})
        for value in [condition.get("text"), *(condition.get("aliases") or [])]:
            if isinstance(value, str) and value.strip():
                terms.setdefault(value.strip(), None)
    return {**snapshot, "conditions": {kind: list(terms) for kind, terms in grouped.items()}}
