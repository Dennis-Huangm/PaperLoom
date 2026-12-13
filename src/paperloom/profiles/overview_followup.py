"""Decide which concrete overview evidence gaps still warrant a lookup or a reading."""
from __future__ import annotations

from dataclasses import dataclass
import re

from ..papers.paper_data import base_id, requested_version
from ..runtime.model_access.settings import ARXIV_ID_RE
from .overview_evidence import _blocks, _SCALE


def passage_terms(passage):
    phrase = " ".join(passage.casefold().split())
    parts = re.split(r"\s+/\s+|[;；、]", phrase)
    return sorted({part.strip() for part in parts if part.strip()}, key=lambda s: (-len(s), s))


def locate_passage(passage, document):
    """Treat a slash-separated reading request as alternatives, not a literal chapter."""
    text = " ".join(document.casefold().split())
    terms = passage_terms(passage)
    return [term for term in terms if term in text][:3]


@dataclass(frozen=True)
class OverviewFollowup:
    question: str
    available: str
    tool: str
    query: str
    alternate_query: str
    requires_original: bool
    passage: str = ""

    @classmethod
    def from_selection(cls, items, questions=()):
        result = []
        for item in items:
            if not isinstance(item, dict):
                continue
            fields = {}
            for key in ("question", "available", "tool", "query", "alternate_query"):
                value = item.get(key)
                fields[key] = value.strip()[:250] if isinstance(value, str) else ""
            number = item.get("question_number")
            if type(number) is int and 1 <= number <= len(questions):
                fields["question"] = questions[number - 1]
            if not fields["question"] or not fields["query"] or fields["tool"] not in ("title", "topic", "id"):
                continue
            if fields["tool"] == "id" and not ARXIV_ID_RE.fullmatch(fields["query"]):
                continue
            passage = item.get("passage")
            result.append(cls(**fields, requires_original=item.get("requires_original") is True,
                              passage=passage.strip()[:120] if isinstance(passage, str) else ""))
        return result

    def lookups(self):
        yield self.tool, self.query
        alternate = self.alternate_query
        if self.tool == "title" and not alternate:
            alternate = self.query.partition(":")[0].strip()
        if alternate and alternate.casefold() != self.query.casefold():
            short_title = self.tool == "title" and self.query.casefold().startswith(alternate.casefold() + ":")
            yield ("title" if short_title else "topic"), alternate
        elif self.tool == "title":
            yield "topic", self.query

    def assess(self, search, sources):
        """Return the next distinct action and an evidence-based note for the author."""
        lookups = list(self.lookups())
        keys = {(tool, query.casefold()) for tool, query in lookups}
        outcomes = [o for o in search.outcomes if (o.tool, o.query.casefold()) in keys]
        found = {aid for outcome in outcomes for aid, _ in outcome.found}
        prefix = f"{self.question}（{self.query}）"
        if self.tool == "id":
            version = requested_version(self.query)
            matched = [s for s in sources if s["arxiv_id"] == base_id(self.query)
                       and (version is None or s["version"] == version)]
        elif self.tool == "title" and (":" in self.query or not any(o.tool == "topic" and o.found for o in outcomes)):
            # A title search can return related papers. For a named target, use
            # the title (or its distinctive prefix) to identify the selected hit.
            title = self.query.casefold()
            short = title.partition(":")[0].strip()
            matched = [s for s in sources if s["title"].casefold() == title or (
                s["arxiv_id"] in found and s["title"].casefold().partition(":")[0].strip() == short)]
        else:
            matched = [s for s in sources if s["arxiv_id"] in found]
        if matched:
            if not self.requires_original:
                return None, ""
            originals = [s for s in matched if s["material"] == "fulltext"]
            terms = passage_terms(self.passage)
            if any(not terms or set(terms).intersection(s.get("passages", [])) for s in originals):
                return None, ""
            reads = {(o.query, o.read_version): o for o in search.outcomes
                     if o.tool == "read" and o.passage.casefold() == self.passage.casefold()}
            candidates = originals or matched
            source = next((s for s in candidates if (s["arxiv_id"], s["version"]) not in reads), candidates[0])
            aid = source["arxiv_id"]
            previous = reads.get((aid, source["version"]))
            if originals:
                note = f"{prefix}：已取得原文，尚未定位到指定短语 {self.passage}。"
            else:
                label = "仅取得摘要" if source["material"] == "abstract" else "仅取得本地报告摘录"
                note = f"{prefix}：{source['title']} {label}，尚无可供比较的原文摘录。"
            if previous:
                return None, note
            if not search.remaining:
                return None, note + "剩余额度不足，未能进一步查阅原文。"
            return {**self._action("read", aid), "passage": self.passage}, note

        tried = {(row.tool, row.query.casefold()) for row in outcomes}
        action = next((self._action(tool, query) for tool, query in lookups
                       if (tool, query.casefold()) not in tried), None)
        explanations = []
        for row in outcomes:
            if row.error:
                outcome = "请求未完成（" + row.error + "）"
            elif row.found:
                outcome = "命中候选，入选材料中未确认所需文献"
            else:
                outcome = "未命中"
            explanations.append(f"{row.query} {outcome}")
        status = "；".join(explanations) or "本次未执行该项定向检索"
        if action and not search.remaining:
            status += "，剩余额度不足以继续补查"
        return action, f"{prefix}：{status}。"

    def _action(self, tool, query):
        reason = self.question
        if self.available:
            reason += "（已有材料：" + self.available + "）"
        return {"tool": tool, "query": query, "reason": reason}


def question_lookups(rows, questions):
    """Index optional topic hints by planned question, never by returned paper IDs."""
    hints = {}
    if not isinstance(rows, list):
        return hints
    for row in rows:
        if not isinstance(row, dict) or row.get("tool", "topic") != "topic":
            continue
        number = row.get("question_number")
        if type(number) is not int or not 1 <= number <= len(questions):
            continue
        question = questions[number - 1]
        for key in ("query", "alternate_query"):
            query = row.get(key)
            if isinstance(query, str) and query.strip():
                queries = hints.setdefault(question, [])
                query = " ".join(query.split())[:250]
                if len(queries) < 2 and query.casefold() not in {q.casefold() for q in queries}:
                    queries.append(query)
    return hints


def uncovered_questions(search, sources):
    assigned = {source.get("question") for source in sources}
    return [q for q in search.questions if q not in assigned]


def next_followup(pending, search, assessments, *, uncovered=(), hints=None, exclude=()):
    """Give each question a first lookup before spending the rest on alternatives."""
    tried = {(o.tool, o.query.casefold()) for o in search.outcomes}
    attempts = {}
    for gap in pending:
        keys = attempts.setdefault(gap.question, set())
        keys.update((tool, query.casefold()) for tool, query in gap.lookups())
    for question in uncovered:
        attempts.setdefault(question, set()).update(
            ("topic", query.casefold()) for query in (hints or {}).get(question, ()))
    candidates = []
    for gap, (action, _) in zip(pending, assessments):
        if action:
            previous = len(attempts[gap.question] & tried)
            candidates.append((previous, gap.question not in uncovered, action))
    # A hit may be a paper already selected for an unrelated question. Only
    # the editor's current assignments determine whether to stop these probes.
    for question in uncovered:
        queries = (hints or {}).get(question, ())
        previous = len(attempts[question] & tried)
        for query in queries:
            if ("topic", query.casefold()) not in tried:
                candidates.append((previous, False, {"tool": "topic", "query": query, "reason": question}))
                break
    candidates = [entry for entry in candidates if (entry[2]["tool"], entry[2]["query"].casefold(),
                                                    entry[2].get("passage", "").casefold()) not in exclude]
    if not candidates:
        return None
    _, covered, action = min(candidates, key=lambda item: item[:2])
    return {**action, "uncovered": not covered}


_GAP = re.compile(r"材料不足|摘录.{0,8}(?:没|未|不)|未给出|无法判断|尚不明确|缺少.{0,18}(?:数据|对照|结果|证据)|"
                  r"未提供|未给|没有.{0,20}(?:直接|消融|分项|对照|给出|数值|提供)|尚未比较|仍缺|缺少.{0,18}实验|需要补查|仍需.{0,12}(?:比较|对照|实验)|"
                  r"缺乏|未说明|尚无|未报告|尚未验证|无法确定|有待验证")


def polish_openings(draft):
    """Remove empty lead-ins only after the author has had a chance to investigate."""
    boundary = r"(?m)(^|[。！？]|\*\*[ \t]*)"
    draft = re.sub(boundary + r"当前可支持的回答是[：:，,][ \t]*", r"\1", draft)
    draft = re.sub(boundary + r"(?:在)?(?:本次|当前|现有)?(?:提供的?|入选的?)?(?:论文)?(?:材料|摘录|候选文献)(?:中|里)[，,][ \t]*", r"\1", draft)
    return re.sub(boundary + r"(?:目前|现有|当前)?材料不足以判断([^。，；！？\n|\[\]]{1,100})。",
                  r"\1\2，仅凭上述实验还不能确定。", draft)


def _local_tables(gaps, evidence, documents):
    """Resolve named missing settings against omitted tables before a network lookup."""
    for gap in gaps:
        refs = set(re.findall(r"\[(\d+)\]", gap))
        if len(refs) != 1:
            continue
        number = int(next(iter(refs)))
        if not 1 <= number <= len(evidence):
            continue
        source = evidence[number - 1]
        if source["material"] != "fulltext":
            continue
        original = documents.get((source["arxiv_id"], source["version"]))
        terms = re.findall(r"(?<![a-z0-9])(?:\d+(?:\.\d+)?[bm]|[a-z][a-z0-9-]{3,}\+{0,2}|\d+\.\d+)(?![a-z0-9])",
                           gap.casefold())
        if not terms or not original:
            continue
        for _, block, table in _blocks(original, 900, 5000, set(terms)):
            if not table:
                continue
            caption = re.search(r"(?im)^(?:table|表)\s*(?:[a-z]\.?)?\d+(?:\.\d+)*[.:： ]", block)
            if not caption or block in source["text"]:
                continue
            if any(term in block.casefold() for term in terms):
                yield {"tool": "read", "query": source["arxiv_id"], "passage": caption[0].strip(),
                       "reason": "核对正文提到的实验设置：" + gap[:140]}
                break


def research_targets(snapshot, plan):
    """Use the user's own terms, including constraints omitted by the question planner."""
    description = snapshot.get("description", "")
    topic = " ".join([description, *snapshot.get("keywords", []),
                      *(c["text"] for c in snapshot.get("conditions", [])
                        if c.get("kind") == "topic" and c.get("text"))])
    terms = {}

    def add(term):
        term = term.strip()
        if 1 < len(term) <= 48 and term.casefold() in topic.casefold():
            terms.setdefault(term.casefold(), term)

    for scale in _SCALE.findall(topic):
        add(scale)
    named = plan.get("targets")
    if isinstance(named, list):
        for term in named[:16]:
            if isinstance(term, str):
                add(term)
    for term in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]+[+]*", description or topic):
        if any(c.isalpha() for c in term) and (not term.islower() or any(c.isdigit() for c in term)):
            add(term)
    return list(terms.values())[:20]


def _mentions(term, text):
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9+])", text, re.I))


def _scale_lookups(targets, draft, evidence, documents):
    """Check the appendix for measured changes at the requested model sizes."""
    scales = {term.casefold() for term in targets if _SCALE.fullmatch(term)}
    if not scales:
        return
    for item in evidence:
        aid = item["arxiv_id"]
        original = documents.get((aid, item["version"]))
        if item["material"] != "fulltext" or not original:
            continue
        for _, block, table in _blocks(original, 900, 5000, scales):
            if table:
                continue
            sentence = " ".join(block.split())
            for match in _SCALE.finditer(sentence):
                if match[0].casefold() not in scales:
                    continue
                # A single zero-shot baseline or a reference to an unrelated
                # appendix is not a measured before/after comparison.
                window = sentence[match.start():match.start()+110]
                pair = re.search(r"(\d+\.\d+)%?\s*(?:to|→|->)\s*(\d+\.\d+)%?", window, re.I)
                if not pair or all(score in draft for score in pair.groups()):
                    continue
                passage = window[:pair.end()]
                if " / " in passage or re.search(r"[;；、]", passage):
                    continue
                yield {"tool": "read", "query": aid, "passage": passage,
                       "reason": f"核对研究方向指定的 {match[0]} 实验，区分训练前后、参数更新方式及评测集"}
                break


def _goal_context(targets, draft, evidence):
    """Compact pointers for the planner. A name appearing in prose is not proof."""
    rows = []
    lines = [line for line in draft.splitlines() if line.strip() and not line.startswith("#")]
    for term in targets:
        entries = [item for item in evidence if _mentions(term, item["text"])]
        mentions = [line for line in lines if _mentions(term, line)]
        sample = max(mentions, key=lambda line: (bool(re.search(r"\[\d+\]", line)),
                                                 bool(re.search(r"\d+\.\d+", line))), default="")
        pos = sample.casefold().find(term.casefold())
        rows.append({"目标": term, "原文摘录命中编号": [e["number"] for e in entries if e["material"] == "fulltext"],
                     "正文片段": sample[max(0, pos-44):pos+86]})
    return rows


def writing_probe(draft, search, sources, evidence, documents, *, targets=(), topic="", checks=None, leads=()):
    """Recover a missing local comparison before planning another external search."""
    gaps = []
    for line in draft.splitlines():
        refs = set(re.findall(r"\[\d+\]", line))
        for sentence in line.split("。"):
            if _GAP.search(sentence):
                gap = sentence.strip()[:260]
                if len(refs) == 1 and not re.search(r"\[\d+\]", gap):
                    gap += next(iter(refs))
                gaps.append(gap)
    if not gaps and checks is None:
        return None
    actions = {}
    for row in _scale_lookups(targets, draft, evidence, documents):
        actions.setdefault((row["query"], row["passage"]), row)
    for row in _local_tables(gaps[:8], evidence, documents):
        actions.setdefault((row["query"], row["passage"]), row)
    local = [row for row in actions.values()
             if not any(o.tool == "read" and o.query == row["query"]
                        and o.passage.casefold() == row["passage"].casefold()
                        for o in getattr(search, "outcomes", ()))]
    if local:
        if checks is not None:
            checks.append({"stage": "local", "papers": [row["query"] for row in local[:3]]})
        return {"actions": local[:3], "local": True}
    if not search.remaining:
        return None
    pointers = _goal_context(targets, draft, evidence)
    inventory = [{"编号": i, "id": s["arxiv_id"], "题名": s["title"][:90], "来源": s["material"]}
                 for i, s in enumerate(sources, 1)]
    request = search.plan(
        ("检查初稿中未解决的具体问题。" if gaps else "独立审查研究目标的实验覆盖情况。")
        + "逐项对照用户目标与成稿，即使写作流畅也要检查遗漏。目标词命中、拟议实验、相邻模型结果都不代表有直接对照。"
        "核查模型系列和各规模、微调方式、数据来源和迁移评测，尤其检查这些条件是否在同一实验中成立。"
        "返回 checks 和 actions 两个数组。checks 每项为目标原词 target、判断 status（直接/相邻/待查）、"
        "已核对的入选编号 papers。仅列对研究重要的目标。摘要不能证明具体实验。"
        "仍有可执行线索时给出最多三项 actions，每项写明 reason。先 read 仅有摘要的关键论文或指定原文附录短语。"
        "可按历史线索的实际 id 重新检索论文，或使用不同的 topic、title、引用关系寻找对照，避免重复搜索。"
        "不要仅因未提到某词强行找论文，不要将未检索到当作领域结论。确无有价值的新线索时 actions 为空。",
        {"用户方向": topic[:1400], "逐项目标": pointers, "入选": inventory,
         "待核实": gaps[:5], "历史线索（仅作检索起点）": list(leads)[:10],
         "已用查询": [o.query[:60] for o in search.outcomes[-16:]],
         "核心问题": search.questions[:6]}, can_read=True)
    rows = request.get("checks")
    if checks is not None:
        valid = [r for r in rows[:24] if isinstance(r, dict) and r.get("target") in targets
                 and r.get("status") in ("直接", "相邻", "待查")] if isinstance(rows, list) else []
        checks.append({"stage": "audit", "targets": pointers,
                       "assessment": [{"target": r["target"], "status": r["status"],
                                       "papers": [n for n in r["papers"] if type(n) is int and 1 <= n <= len(sources)]
                                       if isinstance(r.get("papers"), list) else []} for r in valid]})
        if not gaps and targets and not valid:
            return None
    return {"actions": request["actions"]} if request.get("actions") else None
