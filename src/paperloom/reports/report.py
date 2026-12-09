from __future__ import annotations

import inspect
import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from functools import partial

from ..config import LLMConfig
from ..runtime.model_access.llm import LLMClient, ReportOutputError
from ..runtime.model_access.model_budget import ModelBudgetExceeded
from ..papers.models import FigureCandidate, Paper, ParsedPaper, VerifiedMetadata
from ..utils import normalize_space
from ..runtime.jobs.task_runtime import TaskCancelled, task_warning, task_progress, task_checkpoint
from .report_checkpoint import REWRITE_STAGE, TABLE_ORGANIZATION_STAGE, CheckpointWriteError, current_report_checkpoint, file_digest, request_stage
from .evidence import EVIDENCE_GUIDANCE, source_table_inventory
from .report_citations import strip_tokens
from .quality import QUALITY_GUIDANCE
from ..sources.source_spans import (
    source_spans,
    span_batches,
    span_material,
    cited_span_material,
    ground_note_quotes,
    normalize_grouped_source_ids,
    ID_GUIDANCE,
    SYNTHESIS_ID_GUIDANCE,
)
from .report_metadata import metadata_link, protect_metadata
from .tables.table_extraction import normalize_table_titles
from .tables.report_tables import ReportTables, GeneratedReport
from .report_figures import expand_experiment_groups, experiment_material, figure_number, figure_reading, render_experiment_figures


CHUNK_SYSTEM = """你是严谨的 AI 论文阅读助手。仅依据提供的论文片段抽取信息，不得补写不存在的结论。
保留数据集、指标、模型、公式和数值的原名；保留连续原文摘录以便后续定位。使用清楚的中文，压缩重复表述而非方法细节。
方法证据按原文模块或步骤分别记录：输入及来源 → 实际操作与中间表示 → 输出及接收它的下一步，并保留作者说明的设计目的。保留分支、循环、反馈、选择条件及训练与推理的差异；跨片段的依赖保留原名和原文章节线索，未在本片段说明的连接保持未知。
核心改动展开到实际计算或处理动作，不能把具体操作缩写成“融合特征”“优化”“增强表示”等功能标签。常规组件简述其在本文中的作用。方法细节在附录、图注或算法中出现时同样提取，不因实验表格较多而省略。
如果片段（含附录）包含具体算法发现、跨任务反复出现的共性机制、算法伪代码或典型源码实现，保留其核心步骤、触发条件和对应公式，不要压成一句泛泛概括。
单独保留原文案例中贯穿方法的输入、中间状态和输出，注明它是案例还是实验结果；没有案例时不在抽取阶段创造示例。为方法操作、公式和案例保留对应原文摘录及证据 ID，供合成阶段连接不同片段。
如果片段包含关键公式（包括附录中的指标定义），必须同时提取公式、符号定义、它连接的输入输出以及作者给出的设计目的。
同时留意实验可信度与审稿疑点信号：如自有基线与成熟开源强基线的落差、跨随机种子的极端方差或双峰现象、消融是否混杂多个变量、统计检验是否显著、基准是否饱和或存在截断/死代码，凡原文有依据即如实记录并附出处。
保留本片段出现的作者机构、代码/数据集/项目链接和复现参数，不要因其位于脚注或附录而省略。
逐表保留实验表格，使用含原文 Table 编号的标题和 Markdown 表格，保留各模型行、表头、条件、单位与脚注；不要只摘最优结果。逐字保留原表列名和模型行标签，包括名称的缩写，不扩展版本后缀；中文解释写在表格外。跨片段表格不猜测缺失部分。
原文表格与正文数值不一致时，矩阵内逐字保留原表数值，在表注单独说明差异；不得用正文、常识或其他版本的值“纠正”原表，不能添加原表没有的星号。原表空白单元格保持为空；若题注规定空白沿用基线，则在表注完整保留该规则，不写成“未提供”、不填充推测值。原表未命名的行标签列保留空表头，不另造“变体行”或“条件/变体”等标题。
数学表头及数值必须保留上下标和数量级，用 LaTeX 或 Unicode 上下标表达。例如参数量单位 ×10⁶ 不能平铺成 ×106，FLOPs 的 10¹⁸ 不能写成 1018；对照解析正文中的数学标记与原文上下文，不能因 PDF 文本平铺而丢失幂次。
表格说明与脚注用自然中文解释具体含义，明确规模、单位、指标方向和比较条件；保留必要英文列名，不能只贴英文表注或生硬逐词翻译。
每张表只写一个带原表号的标题和一段中文表注；不另写“原文标题”“表注说明”等重复包装，不把标题再复制到表注。中文表注完整保留单位、条件、符号和脚注，但同一含义只解释一次；结果趋势分析放在正文，不在表注中重复。
逐图保留正文实验图的原 Figure 编号、实验条件、比较对象、结果趋势及作者分析，不因图像无法解析而省略正文支持的结果。
片段编号是内部处理顺序，不是 PDF 页码，也不是可引用的原文位置。"""


def source_supplement(parsed: ParsedPaper) -> str:
    """Pass bounded original front matter and URL contexts past lossy chunk notes.

    Keep raw line breaks (including wrapped URLs); this is source material, not
    a resolved link inventory or a claim that a URL is reachable or relevant.
    """
    front = parsed.page_texts[0] if parsed.page_texts else parsed.text
    front = front[:5000]
    blocks = ["首页原文节选（可能截断；作者自述不等于外部核验）：\n" + front]
    # Also examine parser Markdown, which may retain URLs lost by PDF extraction.
    texts = [*parsed.page_texts, parsed.text]
    seen = set()
    for text in texts:
        for match in re.finditer(r"https?://[^\s<>]+", text):
            start = max(0, match.start() - 100)
            end = min(len(text), match.end() + 220)
            excerpt = text[start:end].strip()
            key = normalize_space(excerpt)
            if not key or key in seen or excerpt in front:
                continue
            seen.add(key)
            blocks.append("链接附近原文（可能属于参考文献，需判断归属）：\n" + excerpt[:500])
            if len(seen) == 12:
                return "\n\n".join(blocks)
    return "\n\n".join(blocks)


CORE_METHOD_GUIDANCE = """“核心方法”必须比摘要更深入，并独立于“方法图解析”完成以下说明：
- 先给出方法总览，说明输入、输出、整体数据流以及训练与推理阶段的区别；
- “关键模块与流程”按实际依赖关系展开：每个关键模块说明输入从哪里来、具体做了哪些操作、产生什么中间结果、交给哪个后续步骤，以及作者给出的设计目的。连接跨片段的同名模块，保留决定方法行为的分支、循环、反馈和选择条件，使读者能解释这一步怎样改变输入及下一步怎样使用其结果；
- 常规组件简述作用，作者的核心改动展开实际机制；仅写“融合特征”“优化表示”等效果描述不算解释操作。依论文复杂度决定模块数量和篇幅，不能为简短而删去关键操作，也不强行为所有论文套用训练流程；
- 如果证据中存在关键公式，逐个保留在对应步骤附近。对理解后续方法最重要的少数公式，在原式前先提出读者能判断的具体问题，用一个小例子把问题讲清。优先选论文案例并标出处；自拟时在例子开头标明“教学示例（非论文实验结果）”。可给出假设输入和简化条件，让读者手算出结果，再把例子中的量对应到原式，说明这个结果怎样影响判断。相连的公式尽量沿用同一情境，只补读懂当前步骤所需的前置知识；
- 定义所有主要符号，解释计算顺序与输入输出，说明原文支持的设计动机、优化目标，以及它如何影响训练信号、推理决策或最终结果。示例中的假设值与算得的值只用于解释，不作为论文实测数据或作者结论；
- 公式解析必须紧跟对应公式，不得只翻译公式前后的原文，也不得根据常识虚构论文没有给出的公式、符号含义或因果结论；
- 模块展开后提供简短“流程走读”。开头注明“论文案例”及出处或“教学示例（非论文实验结果）”。优先承接前文已讲过的例子，从具体输入串起各步的中间状态和最终输出，避免重复手算。教学示例仅将已有机制实例化。材料不足以串起某步时，就地说明“当前材料未能确认”的具体连接，保留未知；
- 解释深度来自原文支持的操作与依赖，不能用猜测补齐细节：原文只称“占位符”时保留该称呼，不自行指定形状或数据结构；未找到训练说明时，区分“已描述的推理流程”和“未能确认的训练安排”，不能据此断言无需训练。分析性解释与作者明确给出的设计目的分别表述；
- 正文即使不读图下注解也应能读懂完整方法链。可引用 Figure 编号对应模块，允许讲解必需的信息重合；图下注解负责图中框、箭头和符号的对应，不能以“见图”替代正文机制解释。AI 图解仅作辅助线索，具体机制以原文正文、公式、算法和图注为依据；
- 使用“方法总览”“关键模块与流程”“流程走读”等三级标题组织阅读；公式与解释就近放置，避免另起小节重复讲一遍流程。若论文没有关键公式，则自然省略，不得生成占位说明。"""


REPORT_SECTION_ORDER = (
    "基本信息表",
    "一句话总结",
    "为什么值得阅读",
    "研究问题与背景",
    "核心方法",
    "主要贡献",
    "实验设置",
    "关键结果",
    "与已有工作的区别",
    "局限性",
    "可复现性",
    "论文速记卡",
)

REWRITE_TEMPERATURE = 0.35

_CORE_SECTIONS = ("研究问题与背景", "核心方法", "实验设置", "关键结果", "局限性")

REWRITE_SYSTEM = """你是擅长把顶会 AI 论文讲透的资深研究员兼审稿人。你的任务是将下面的中文“事实底稿”改写为好读、有直觉、有批判性思考、同时严格忠实于原文事实的精读报告。
你不是翻译官，也不是摘要压缩器；要像带研究生精读论文一样，先帮读者建立直观认识，再拆清真正关键的方法机制与实验证据。"""

REWRITE_GUIDANCE = """请按以下 6 条标尺把事实底稿重构为面向人类读者的中文精读报告：

1. **信息分层与认知动线**：
   - 正文只为“把论文讲懂”服务，聚焦核心直觉、关键机制、代表性证据与批判判断，不再逐行复述长尾附录和大表细节（完整数据已由折叠原表托底）。
   - 保持底稿原有的核心二级标题顺序（`## 一句话总结`、`## 为什么值得阅读`、`## 研究问题与背景`、`## 核心方法`、`## 主要贡献`、`## 实验设置`、`## 关键结果`、`## 与已有工作的区别`、`## 局限性`、`## 可复现性`），并在文末新增 `## 论文速记卡`（5–6 条凝练卡片：核心问题 / 核心难点 / 核心做法 / 关键结果 / 核心发现或亮点 / 研究空白）。
   - `## 一句话总结` 用 2–3 句自然短话先交代“这篇论文到底在做什么、和传统做法最本质的区别是什么”，再给最关键的量化结果；不要写 120 字以上的嵌套长句。

2. **先直觉后定义**：
   - 每个核心问题、方法模块或公式出场前，先用 1–2 句大白话说清“为什么需要它、它在直觉上做什么”，再落回严谨定义与原式。
   - 关键公式把各项直观含义拆开解释（例如“利用项 + 探索项”），必要时用承接上下文的**教学示例**（标明 `教学示例（非论文实验结果）`）或简短可读的简化伪代码（标明 `根据原文整理的简化流程，非官方源码`）帮助读者一眼看穿执行过程；没有关键公式或伪代码时不硬凑。

3. **去翻译腔、术语白话化与短段节奏**：
   - 领域通用英文专词（如 RL、SAC、PPO、DQN、UCB、Huber Loss、TD Error、LoRA、Symlog 等）直接保留英文原名，不生硬直译；
   - 把生硬的英译书面名词串（如“墙钟时间上限造成的删失偏差”“非负相对适应度增益作为臂奖励”“自举目标”“退化槽位”）改写为自然中文，首次出现必要生僻概念时先说人话再括号附原词；
   - 普通叙述段落控制在 2–4 句，避免超过 200 字的密文墙和多层嵌套定语；善用简洁加粗突出真正关键的结论与动作。

4. **通用审稿人批判视角与问题导向小节**：
   - 在 `## 核心方法` 和 `## 关键结果` 内，围绕这篇论文最值得追问的问题组织三级标题（例如“方法到底在优化什么？”“强基线还有效吗？”“独立搜索到底发现了什么机制？”“消融实验真的证明每个模块有效吗？”），按论文类型自适应展开，不机械套固定模板；
   - 主动区分“作者的宣传性结论”和“数据实际支撑的边界”，把弱基线落差、跨种子极端方差、消融混杂或统计显著性不足讲透；
   - 全程保持通用研究者与审稿人视角，不围绕特定研究方向或私人课题规划发散，若底稿出现方向推荐分数或私人课题关联措辞予以剔除；
   - `## 局限性` 继续严格拆分为“作者明确陈述”和“基于报告材料的分析者推断”，后者每条带“推断”标签。

5. **助读元素与原文事实严格隔离**：
   - 可适度引入以下助读手段，并与原文事实清晰隔离：
     - **概念对照小表**（如外层/内层循环对比、两类不确定性对比）；
     - **精读对照小表**（在折叠原表前用 3–7 行提炼最能说明问题的代表性对比，例如弱基线 vs 强基线反差；**严禁在自拟小表的标题中出现 `Table N` 或 `表 N`**，改在表前一句写“以下核心代表项摘自 Table N，完整数据见下方折叠原表”）；
     - **基础 Mermaid 流程图**（至多 1–2 个，使用 ```mermaid 代码块，仅限简单 `flowchart LR` 或 `flowchart TD`，含括号/冒号等特殊字符的节点标签一律用双引号包裹，如 `A["阶段 1（单组件）"]`，并在图前标明“流程示意”）；
   - 严禁捏造底稿中没有的实验数值、公式结论或作者声明；不加入“论文二刷 Checklist”或“自测题”。

6. **必须原样保留的硬性结构与数据槽位**：
   - 原样保留底稿文首的 `# 标题` 和基本信息表（不要改写作者拼写、链接或字段）；
   - 原样保留底稿中全部 `[[表格:table-N]]` / `[[表格:table-N|展开]]` / `[[表格:table-N|折叠]]` 位置指令（独立成行，不删不改 id，不另抄完整冻结原表）；
   - 原样保留底稿中全部 `:::实验图组 ... :::` 块（不增删图号，不在组外逐图复述）；
   - 仅在关键实验数值、核心公式、具体方法机制和重要局限论断处保留底稿中**逐字不变**的 `[[证据ID:...]]`（通常每段或关键论断保留 1–2 个代表性出处），普通过渡句、白话解释和教学示例不硬塞引用；严禁修改、拼接或编造 ID；
   - 所有数学公式使用标准 LaTeX（行内 `\\(...\\)`、独立 `\\[...\\]`）；不输出“方法图解析”“主图说明”“阅读建议”“核验备注”。"""


def accept_rewritten_draft(fact_draft: str, rewritten: str) -> bool:
    """Reject empty, severely truncated, or structurally broken rewrites."""
    if not isinstance(rewritten, str) or not rewritten.strip():
        return False
    cleaned = rewritten.strip()
    fact_clean = fact_draft.strip()
    fact_h2 = {m.group(1).strip() for m in re.finditer(r"(?m)^##\s+([^\n]+?)\s*$", fact_clean)}
    rewritten_h2 = {m.group(1).strip() for m in re.finditer(r"(?m)^##\s+([^\n]+?)\s*$", cleaned)}
    if fact_h2 and not rewritten_h2:
        return False
    required = {heading for heading in _CORE_SECTIONS if heading in fact_h2}
    if not required.issubset(rewritten_h2):
        return False
    if len(fact_clean) >= 600 and len(cleaned) < len(fact_clean) * 0.30:
        return False
    fact_tables = set(re.findall(r"\[\[表格:(table-\d+)", fact_clean))
    if fact_tables:
        rewritten_tables = set(re.findall(r"\[\[表格:(table-\d+)", cleaned))
        if not fact_tables.issubset(rewritten_tables):
            return False
    fact_figures = {
        int(n)
        for m in re.finditer(r"(?m)^:::实验图组[ \t]+([\d ,，、]+)", fact_clean)
        for n in re.findall(r"\d+", m[1])
    } | {int(n) for n in re.findall(r"\[\[实验图:figure-(\d+)\]\]", fact_clean)}
    if fact_figures:
        rewritten_figures = {
            int(n)
            for m in re.finditer(r"(?m)^:::实验图组[ \t]+([\d ,，、]+)", cleaned)
            for n in re.findall(r"\d+", m[1])
        } | {int(n) for n in re.findall(r"\[\[实验图:figure-(\d+)\]\]", cleaned)}
        if not fact_figures.issubset(rewritten_figures):
            return False
    return True


def normalize_report_title(report: str, paper_title: str) -> str:
    """Replace a literal prompt placeholder with the verified paper title."""
    return ReportGenerator._normalize_title(report, paper_title)


def _call_llm_chat(llm, system: str, user: str, *, temperature: float | None = None) -> str:
    if temperature is not None:
        try:
            params = inspect.signature(llm.chat).parameters
            supports_temp = "temperature" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            supports_temp = False
        if supports_temp:
            return llm.chat(system, user, temperature=temperature)
    return llm.chat(system, user)


def _pop_section(markdown_text: str, heading: str) -> tuple[str, str]:
    pattern = re.compile(
        rf"(?ms)^##\s+{re.escape(heading)}\s*\n(.*?)(?=^##\s+|\Z)"
    )
    match = pattern.search(markdown_text)
    if not match:
        return "", markdown_text
    content = match.group(1).strip()
    return content, markdown_text[: match.start()] + markdown_text[match.end() :]


def _pop_subsection(markdown_text: str, heading: str) -> tuple[str, str]:
    pattern = re.compile(
        rf"(?ms)^###\s+{re.escape(heading)}\s*\n(.*?)(?=^(?:##|###)\s+|\Z)"
    )
    match = pattern.search(markdown_text)
    if not match:
        return "", markdown_text
    content = match.group(1).strip()
    return content, markdown_text[: match.start()] + markdown_text[match.end() :]


def _remove_all_subsections(markdown_text: str, heading: str) -> tuple[list[str], str]:
    """Remove every matching H3 block instead of leaving later duplicates behind."""
    removed: list[str] = []
    while True:
        content, updated = _pop_subsection(markdown_text, heading)
        if updated == markdown_text:
            return removed, markdown_text
        if content:
            removed.append(content)
        markdown_text = updated


def _normalize_top_level_sections(markdown_text: str) -> str:
    """Keep one canonical H2 sequence while retaining unknown appendices at the end."""
    title_match = re.match(r"(?s)\s*(#\s+[^\n]+)\n(.*)", markdown_text)
    if not title_match:
        return markdown_text
    title, remainder = title_match.groups()
    matches = list(re.finditer(r"(?m)^##\s+([^\n]+?)\s*$", remainder))
    if not matches:
        return markdown_text
    preamble = remainder[: matches[0].start()].strip()
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(remainder)
        sections.append((match.group(1).strip(), remainder[match.end() : end].strip()))

    by_heading: dict[str, list[str]] = {}
    for heading, content in sections:
        by_heading.setdefault(heading, []).append(content)
    ordered: list[str] = [title]
    if preamble:
        ordered.append(preamble)
    for heading in REPORT_SECTION_ORDER:
        contents = [item for item in by_heading.pop(heading, []) if item]
        if contents:
            # Repeated H2 headings are consolidated rather than silently discarded.
            ordered.append(f"## {heading}\n\n" + "\n\n".join(contents))
    for heading, contents in by_heading.items():
        content = "\n\n".join(item for item in contents if item)
        ordered.append(f"## {heading}" + (f"\n\n{content}" if content else ""))
    return "\n\n".join(ordered)


def _strip_generated_figure_commentary(markdown_text: str) -> str:
    """Remove model-authored Figure H3 blocks; the deterministic figure block owns them."""
    core_match = re.search(
        r"(?ms)^##\s+核心方法\s*\n(.*?)(?=^##\s+|\Z)", markdown_text
    )
    if not core_match:
        return markdown_text
    core = core_match.group(1)
    core = re.sub(
        r"(?ms)^###\s+(?:Figure|Fig\.?)\s*\d+[^\n]*\n.*?(?=^###\s+|\Z)",
        "",
        core,
    )
    core = re.sub(r"\n{3,}", "\n\n", core).strip()
    suffix = markdown_text[core_match.end(1) :].lstrip()
    return markdown_text[: core_match.start(1)] + core + "\n\n" + suffix


def _repair_inline_canonical_headings(markdown_text: str) -> str:
    """Recover a canonical H2 accidentally joined to the preceding paragraph."""
    names = "|".join(re.escape(item) for item in REPORT_SECTION_ORDER)
    return re.sub(
        rf"(?<!\n)(##\s+(?:{names})\s*)",
        lambda match: "\n\n" + match.group(1),
        markdown_text,
    )


def finalize_report_structure(
    markdown_text: str,
    main_figure: FigureCandidate | list[FigureCandidate] | None,
) -> str:
    """Apply the stable outline and place pre-experiment method figures in 核心方法."""
    from .tables.table_quality import normalize_table_separators
    from .evidence import TOKEN
    markdown_text = normalize_table_separators(markdown_text, TOKEN)
    markdown_text = normalize_table_titles(markdown_text)
    markdown_text = _repair_inline_canonical_headings(markdown_text)
    figures = (
        main_figure
        if isinstance(main_figure, list)
        else ([main_figure] if main_figure is not None else [])
    )
    method_figures = [f for f in figures if f.role == "method" and f.image_available]
    markdown_text = re.sub(r"(?s)<!-- method-figures -->.*?<!-- /method-figures -->", "", markdown_text)
    figure_analysis = ""
    for heading in ("主图说明", "主图"):
        content, markdown_text = _pop_section(markdown_text, heading)
        if content and not figure_analysis:
            figure_analysis = content
    for heading in ("方法主图解析", "方法图解析"):
        contents, markdown_text = _remove_all_subsections(markdown_text, heading)
        for content in contents:
            if content and not figure_analysis:
                if heading == "方法主图解析":
                    figure_analysis = content
                else:
                    interpretation = re.search(
                        r"(?ms)^####\s+图示解读\s*\n(.*)$", content
                    )
                    if interpretation:
                        figure_analysis = interpretation.group(1).strip()
    for heading in ("阅读建议", "核验备注"):
        _unused, markdown_text = _pop_section(markdown_text, heading)

    # Older reports exposed the extraction source beneath every image. It is
    # implementation metadata rather than part of the reading explanation.
    markdown_text = re.sub(
        r"(?m)^\*\*(?:Figure|Fig\.?)\s*\d+\s*·\s*(?:arXiv HTML|PDF 第\s*\d+\s*页)\*\*\s*$",
        "",
        markdown_text,
    )

    markdown_text = re.sub(
        r"(?m)^!\[[^\]]*(?:主图|方法图|候选主图)[^\]]*\]\((?:main|method)-figure[^)]*\)\s*$",
        "",
        markdown_text,
    )
    if method_figures:
        markdown_text = _strip_generated_figure_commentary(markdown_text)
        markdown_text = markdown_text.replace("论文候选主图", "论文方法主图").replace(
            "候选主图", "方法主图"
        )
        figure_analysis = figure_analysis.replace("论文候选主图", "论文方法主图").replace(
            "候选主图", "方法主图"
        )
        clean_analysis = re.sub(
            r"(?m)^!\[[^\]]*\]\((?:main|method)-figure[^)]*\)\s*$", "", figure_analysis
        ).strip()
        blocks: list[str] = ["### 方法图解析"]
        for index, figure in enumerate(method_figures, start=1):
            number_match = re.match(r"(?:Figure|Fig\.?)\s*(\d+)", figure.caption, re.I)
            label = f"Figure {number_match.group(1)}" if number_match else f"Figure {index}"
            blocks.extend(
                [
                    f"#### {label}",
                    f"![论文方法图 {label}]({figure.path.name})",
                    "**通俗解读**",
                    *figure_reading(figure),
                    "[查看论文原文](paper.pdf)",
                ]
            )
        if clean_analysis and not all(figure.explanation for figure in method_figures):
            blocks.extend(["#### 图示解读", clean_analysis])
        figure_block = "<!-- method-figures -->\n\n" + "\n\n".join(part for part in blocks if part).strip() + "\n\n<!-- /method-figures -->"
        if re.search(r"(?m)^##\s+核心方法\s*$", markdown_text):
            markdown_text = re.sub(
                r"(?m)^(##\s+核心方法\s*)$",
                lambda match: f"{match.group(1)}\n\n{figure_block.rstrip()}\n\n",
                markdown_text,
                count=1,
            )
    markdown_text = render_experiment_figures(markdown_text, figures)
    markdown_text = _normalize_top_level_sections(markdown_text)
    markdown_text = re.sub(r"\n{3,}", "\n\n", markdown_text).strip() + "\n"
    return markdown_text


class ReportGenerator:
    def __init__(self, llm: LLMClient, config: LLMConfig) -> None:
        self.llm = llm
        self.config = config

    def _chat(self, key, system, user, *, temperature: float | None = None, validate=None):
        if key == TABLE_ORGANIZATION_STAGE:
            # The table organizer commits its checkpoint after resolving the plan's row IDs.
            task_checkpoint()
            with request_stage(key):
                return self.llm.chat(system, user, json_mode=True, retry_on_error=False)
        checkpoint = current_report_checkpoint()
        inputs = [system, user] if temperature is None else [system, user, f"temperature={temperature}"]
        cached = checkpoint.get(key, inputs) if checkpoint else None
        if cached is not None:
            return cached
        task_checkpoint()
        with request_stage(key):
            result = _call_llm_chat(self.llm, system, user, temperature=temperature)
        if checkpoint and (validate is None or validate(result)):
            checkpoint.put(key, inputs, result)
        return result

    def generate(
        self, paper, metadata, parsed, main_figure,
    ) -> str:
        """Return ready-to-read Markdown for standalone callers."""
        from .report_publication import prepare_publication
        composed = self.compose(paper, metadata, parsed, main_figure)
        if not isinstance(composed, GeneratedReport):
            return composed
        text = prepare_publication(composed, paper, metadata, main_figure, composed.tables, finalize_report_structure)
        return GeneratedReport(text, composed.tables, composed.draft, fact_draft=composed.fact_draft)

    def rewrite_for_readability(
        self,
        fact_draft: str,
        paper: Paper,
        *,
        tables: ReportTables | None = None,
        figures: list[FigureCandidate] | None = None,
    ) -> str:
        """Stage 2: rewrite a grounded fact draft into human-readable deep-reading prose."""
        table_hint = (
            "本报告包含的冻结原文表格 ID："
            + "、".join(f"`{t.id}`（{t.caption}）" for t in tables.tables)
            if tables and tables.tables
            else "当前无托管原文表格。"
        )
        experiment_numbers = [
            num
            for f in (figures or [])
            if f.role == "experiment" and (num := figure_number(f)) < 10_000
        ]
        figure_hint = (
            "本报告包含的实验图编号：" + "、".join(f"Figure {n}" for n in experiment_numbers)
            if experiment_numbers
            else "无额外实验图约束。"
        )
        prompt = f"""请将下面这份《{paper.title}》的中文事实底稿改写为面向人类研究者的精读报告。

## 结构槽位提醒
- {table_hint}
- {figure_hint}

{REWRITE_GUIDANCE}

## 待改写的事实底稿
{fact_draft}
"""
        return self._chat(
            REWRITE_STAGE,
            REWRITE_SYSTEM,
            prompt,
            temperature=REWRITE_TEMPERATURE,
            validate=lambda text: accept_rewritten_draft(fact_draft, text),
        )

    def compose(
        self,
        paper: Paper,
        metadata: VerifiedMetadata,
        parsed: ParsedPaper | None,
        main_figure: FigureCandidate | list[FigureCandidate] | None,
    ) -> str:
        if not self.llm.enabled:
            return self._extractive_report(paper, metadata, main_figure)
        if not parsed or not parsed.text.strip():
            return self._extractive_report(paper, metadata, main_figure)
        report_figures = (
            main_figure if isinstance(main_figure, list) else ([main_figure] if main_figure else [])
        )
        checkpoint = current_report_checkpoint()
        if checkpoint:
            checkpoint.configure_model(self.config, self.llm)
        chunks, banks, spans = self.analysis_inputs(parsed)
        evidence_notes = self._analyze_material(paper, parsed, report_figures, chunks, banks)
        try:
            evidence_notes, synthesis_spans, _ = ground_note_quotes(evidence_notes, parsed, spans)
            evidence_notes, cited_material = cited_span_material(evidence_notes, synthesis_spans)
        except Exception:
            evidence_notes = [strip_tokens(note) for note in evidence_notes]
            cited_material = ''
        metadata_text = self._metadata_text(paper, metadata)
        try:
            table_inventory = source_table_inventory(parsed)
            # Import extracted cells without an independent source verdict.
            from .tables.table_organization import organize_tables
            table_catalogue = organize_tables(evidence_notes, table_inventory, parsed, self._chat)
            synthesis_notes = table_catalogue.synthesis_notes(evidence_notes)
        except CheckpointWriteError:
            raise
        except Exception as exc:
            if isinstance(exc, OSError) and not isinstance(exc, (TimeoutError, ConnectionError)):
                raise
            task_warning("表格整理", f"整理失败，已保留分片笔记（{type(exc).__name__}）。")
            table_inventory, table_catalogue, synthesis_notes = [], ReportTables(()), evidence_notes
        evidence_text = "\n\n".join(f"### 片段 {i + 1}\n{note}" for i, note in enumerate(synthesis_notes))
        table_inventory_text = "\n".join(
            f'- Table {item["number"]}（PDF 第 {item["page"]} 页）：{item["title"]}'
            for item in table_inventory
        ) or "PDF 文本未提取到表题。"
        figure_text = (
            "实验章节之前的可靠方法图：\n"
            + "\n".join(
                f"- {figure.caption or '图注未提取到'}；AI 图示解读：{figure.explanation or '未生成'}"
                for figure in report_figures if figure.role == "method"
            )
            if any(figure.role == "method" for figure in report_figures)
            else "没有可靠方法图；跳过方法图解析。"
        )
        task_progress("正文分片已完成，正在整合事实底稿…", 80)
        fact_draft = self._chat(
            "report",
            "你是负责汇总可核验中文论文事实底稿的资深 AI 研究员。元数据和原文证据优先于常识，请完整准确沉淀论文事实、核心机制/算法步骤与公式、实验可信度疑点、表格槽位与出处 ID，供后续精读改写使用。",
            f"""请根据下列材料生成完整 Markdown 事实底稿。

## 已核验/待核验元数据
{metadata_text}

## 方法图材料（正文吸收原文支持的机制与连接，图示小节由程序生成）
{figure_text}

正文须结合原文图注与分片证据讲清方法，不因图下注解已提及某一步就省略它。AI 图示解读不是独立事实依据；只用它帮助对应模块，不据此补造原文未说明的机制。不要重复创建图片链接或逐图讲解小节。

## 实验图材料（按原文顺序，全部保留）
{experiment_material(report_figures)}

用实验图组在对应实验讨论中放置图号，编号必须来自上面的材料。
每张图只展示一次，其他地方用原 Figure 编号引用。混合设置与结果的图保留完整图，按主要用途放置。
设置、数据与评测流程图放“实验设置”，结果对比、定性案例、消融图放“关键结果”。各章节内实验主题沿用原论文顺序。
专门讨论实验图的小节只输出以下结构（示例图号须替换为实际编号）。组内每张图的条件、趋势、局限、原文入口均随图插入。
:::实验图组 2,3
共同结论：用一句中文陈述只有结合这些图才能得出的判断，句末附相应证据 ID。
:::
单张图使用“:::实验图组 N”与下一行“:::”，其中没有共同结论字段。多张图没有共同结论时也省略此字段。
上述图组独占所在主题的小节，不在组外按图逐项复述。其他独立实验结果、表格、实验流程另起主题小节，以正常 Markdown 完整保留。

## 分片证据笔记
{evidence_text}

## PDF 原文表格目录（程序从物理页面提取；表题不是数值依据）
{table_inventory_text}

## 已冻结的原文表格数据（只用于分析；展示由程序完成）
{table_catalogue.prompt_material()}

每张表的 id 唯一。正文在讨论对应实验的小节中，用独立一行的 `[[表格:table-N]]` 选择展示位置。
行数少且列数精简的核心小表可写 `[[表格:table-N|展开]]`；达到 10 行或 6 列的大表与补充矩阵写 `[[表格:table-N|折叠]]`。
N 必须来自上述数据里的实际 id。每个 id 只放一次；其他段落用普通文字引用原表号。
{('不要输出已冻结实验表格的 Markdown 行、表头、Table 标题或表注；标题和指标定义由表格展示统一提供。' if table_catalogue.tables else '当前无托管表格，请直接根据分片笔记保留实验 Markdown 表格、中文标题、条件与脚注；不要使用表格位置指令。')}
正文负责解释结果及其意义，不在表格位置指令前后复述表题、统计口径或单位。不重新抄写矩阵，不输出数据缺失占位行。
正文复述数量时保留原始科学计数法及单位（如 FLOPs 的 ×10^9、参数量 M/B），不要将英文 billion 直接写成“亿”。如需换算，必须核验倍率：1 billion = 10^9 = 10 亿，不能只保留尾数。笔记与冻结表格的数量级不一致时回查原文，不能沿用笔记的换算。
程序会在该位置插入完整已提取表格及原有条件。仅引用未能定位时不影响数值保留。

## 笔记引用的原文片段（程序取回，ID 和文本不能改写）
{cited_material}

## 直接原文补充（未经摘要压缩，同样只作为待分析材料）
{source_supplement(parsed)}

必须按以下顺序输出：
# 原始英文标题
基本信息表（中文标题、作者、机构、arXiv类别、首次公开/修订/正式发表日期、会议或期刊、状态、DOI、链接、元数据来源；作者与机构必须分行，作者拼写优先采用结构化元数据，基础字段最终由程序生成）
## 一句话总结
## 为什么值得阅读
## 研究问题与背景
## 核心方法
## 主要贡献
## 实验设置
## 关键结果
## 与已有工作的区别
## 局限性
其中严格分成“作者明确陈述”和“基于报告材料的分析者推断”，后者必须带“推断”标签。
## 可复现性

要求：
1. 不得声称论文被某会议录用，除非元数据状态为 verified_metadata 或 declared_in_arxiv。
2. 对没有证据的字段写“未核实/论文中未明确说明”。
3. 关键实验数值必须保留支持它的原文片段 ID；不要重新抄写摘录或自行生成页码。
4. 不得将 arXiv 首发日期写成正式发表日期。
5. 所有数学公式必须使用标准 LaTeX：行内公式用 `\\(...\\)`，独立公式用 `\\[...\\]`；不得用普通方括号代替公式定界符。
6. 方法图由后续定稿器统一插入；不得输出“方法图解析”“主图说明”或在核心方法中创建 Figure/Fig. 编号小节。实验图按主题放置位置指令，单图分析由图块呈现。
7. 如果没有可靠方法图，跳过方法图内容，不得写“未提取到主图”等提示；不影响实验图及实验分析。
8. 不得生成“阅读建议”或“核验备注”小节。
9. {CORE_METHOD_GUIDANCE}
10. {SYNTHESIS_ID_GUIDANCE}
11. {QUALITY_GUIDANCE}
12. 不得将内部片段编号当作页码或证据出处；最终输出不出现“第 N/M 片段”。保留原文章节/表号及有效 ID，由系统定位。
13. 写“未提供”前核对全部分片和直接原文补充；仅笔记未保留、公式解析不清或材料截断时，写“当前材料未能确认”，不能断言论文没有提供。
14. 原文明确给出的作者机构和资源网址应保留并注明来自论文；资源链接未经在线可用性验证。不得把参考文献网址当作本文资源，不补造或猜测网址。
15. 公式后保留对应公式的原文片段 ID；定义或相关任务描述不能替代公式自身的出处。原文主结果、与人类评价对齐、关键消融和鲁棒性表由程序从冻结数据展示。你只放置唯一表格 id，不重新创建矩阵；保留对实验条件、任务、指标、轮次、单位和比较基线的解释，不可只分析最优模型。
16. 按研究内容组织实验讨论。原文表号用于读者查阅；不要增加表格覆盖率、核查结果或处理失败的说明。
17. 对“随难度增加均下降”“单调退化”等趋势，逐模型、逐指标检查相邻难度；总体趋势不能写成每一行都成立。存在回升或指标间分歧时给出反例；原文作者的概括与表格观察分开表述，不能把作者概括强化成“不可避免”。
18. 表格放在讨论该实验、比较或成本的正文小节，紧邻解释；同一表不要分别列节选与原文摘录。保留原始表头和模型行标签，不添加“vs.”或“(本文)”等改写；说明放在表格外。不要另设“原文表格摘录”章节。
19. 表格标题使用原表号和内容名称，不添加“部分摘录”“部分数据重现”“具备文本引用之部分”等处理阶段标签。引用是否可定位不决定已提取数值是否应保留；不要用“当前材料截断”替换分片笔记中已有的单元格。确实发现缺失行列时，在对应讨论中说明具体缺失；未完成完整性检查不等于已确认缺失。
20. 务必在正文中保留以下高价值事实弹药供后续精读改写展开：(a) 论文或附录中发现的具体算法机制、共性规律、关键公式和核心算法步骤；(b) 实验可信度与审稿疑点（如弱基线与开源强基线的性能落差、跨种子极端方差或单种子成功、消融是否混杂多变量、统计显著性或饱和任务偏差）。
""",
        )
        task_progress("事实底稿已完成，正在进行面向阅读的精读改写…", 85)
        try:
            rewritten = self.rewrite_for_readability(
                fact_draft, paper, tables=table_catalogue, figures=report_figures
            )
        except (CheckpointWriteError, TaskCancelled, ModelBudgetExceeded, ReportOutputError):
            raise
        except Exception as exc:
            task_warning("精读改写", f"精读改写未完成，已保留事实底稿交付（{type(exc).__name__}）。")
            raw_draft = fact_draft
        else:
            if accept_rewritten_draft(fact_draft, rewritten):
                raw_draft = rewritten
            else:
                task_warning("精读改写", "改写结果不完整或丢失核心章节，已自动回退到事实底稿。")
                raw_draft = fact_draft
        if checkpoint:
            checkpoint.publish(report_ready=True)
        report = expand_experiment_groups(raw_draft, report_figures)
        report = normalize_grouped_source_ids(report)
        report = self._normalize_title(report, paper.title)
        return GeneratedReport(report, table_catalogue, raw_draft, fact_draft=fact_draft)

    def _analyze_material(self, paper, parsed, figures, chunks, banks):
        checkpoint = current_report_checkpoint()
        if checkpoint:
            checkpoint.publish(chunks_total=len(chunks), chunks_done=0)
        notes = [""] * len(chunks)
        completed = 0
        tasks = []
        # Interleave both kinds so a long figure does not hold back all text.
        for index in range(max(len(figures), len(chunks))):
            if index < len(figures):
                tasks.append(("figure", index, partial(self.explain_figure, index, paper, figures[index], parsed)))
            if index < len(chunks):
                tasks.append(("chunk", index, partial(self._analyze_chunk, index + 1,
                    chunks[index], banks[index], parsed, len(chunks))))

        def completed_result(kind, index, result):
            nonlocal completed
            if kind == "chunk":
                notes[index] = result
                completed += 1
                if checkpoint:
                    checkpoint.publish(chunks_done=completed)
            task_progress(f"图示与正文分析：已完成正文分片 {completed}/{len(chunks)}…",
                          65 + round(17 * completed / len(chunks)))

        workers = min(self.config.analysis_workers, len(tasks))
        if workers == 1:
            for kind, index, operation in tasks:
                task_checkpoint()
                completed_result(kind, index, operation())
            return notes

        remaining = iter(tasks)
        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="report-analysis")
        pending = {}

        def submit_next():
            task_checkpoint()
            item = next(remaining, None)
            if item is not None:
                kind, index, operation = item
                pending[executor.submit(copy_context().run, operation)] = (kind, index)

        try:
            for _ in range(workers):
                submit_next()
            while pending:
                task_checkpoint()
                done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for future in done:
                    kind, index = pending.pop(future)
                    completed_result(kind, index, future.result())
                # Inspect the whole completed batch before starting more work.
                for _ in done:
                    submit_next()
        finally:
            # In-flight responses save their own checkpoints before we leave
            # the task/budget context; no queued work survives an error/cancel.
            executor.shutdown(wait=True, cancel_futures=True)
            try:
                task_checkpoint()
            except TaskCancelled:
                pass
            else:
                # A failed sibling must not hide other drained successes from
                # the resumable progress count. Cancellation keeps their files.
                for future, (kind, index) in pending.items():
                    if not future.cancelled() and future.exception() is None:
                        completed_result(kind, index, future.result())
        return notes

    def _analyze_chunk(self, index, chunk, bank, parsed, total):
        table_pages = self._table_pages(parsed, chunk)
        table_material = "\n\n".join(
            f"[PDF 物理第 {page} 页，完整页面文本]\n{parsed.page_texts[page - 1]}"
            for page in table_pages
        ) or "本分片没有可按原表题对应的独立 PDF 表格页面。"
        return self._chat(
            f"chunk-{index}",
            CHUNK_SYSTEM + "\n" + EVIDENCE_GUIDANCE + "\n" + ID_GUIDANCE + "\n" + QUALITY_GUIDANCE,
            f"""这是论文第 {index}/{total} 个片段：

{chunk}

独立 PDF 原文片段（仅供原文分析和引用；窗口可能从词中间开始）：
{span_material(bank)}

本分片表格对应的完整 PDF 物理页（独立于 Docling 的列划分）：
{table_material}

请提取：研究问题、方法机制与算法步骤、关键公式及符号定义、核心发现与具体机制实例（含附录代码或公式）、主要贡献、实验设置、关键结果与数值、实验可信度与审稿疑点信号（如基线强弱落差、极端方差、消融缺口、饱和任务）、作者明确陈述的局限性。
没有出现的项目写“本片段未出现”，不要把 future work 自动当成局限性。
另保留资源链接及附录中的指标定义。
只从完整物理页或正文分片中能够同时确认原表号和表头的材料提取表格。短引用窗口只用来支持分析和引用，即使其中有多行连续数值，也不得据此另建矩阵或编造占位列名。无法确认表号或表头时，可记录原文能支持的分析，完整表格交给含有原表题和表头的分片提取。
解析正文的表头、列数或行列归属与独立 PDF 页面不同，应回查完整页面及其证据 ID，不能把解析器多出的列、重复单元格或分片边界当作原文缺失。
同一原表的全部模型、难度和指标应保留，不能把完整数值行压缩成无列归属的数值串。""",
        )

    def explain_figure(self, index, paper, figure, parsed):
        checkpoint = current_report_checkpoint()
        experiment = figure.role == "experiment"
        if experiment and figure.review_signature and figure.explanation:
            return
        if figure.explanation and not experiment and figure.explanation != figure.caption and re.search(r"[一-鿿]", figure.explanation):
            return
        context = ""
        if parsed and experiment:
            if 0 < figure.page <= len(parsed.page_texts):
                context = parsed.page_texts[figure.page - 1][:10000]
            else:
                context = "\n".join(page for page in parsed.page_texts if figure.caption[:30] in normalize_space(page))[:10000]
        figure.explanation = ""
        figure.explanation_basis = ""
        inputs = ["figure-reading-v5", file_digest(figure.path) if figure.image_available else "missing",
                  paper.title, paper.abstract, figure.caption, figure.role, context] if checkpoint else None
        modes = ("visual", "text") if figure.image_available else ("text",)
        stages = {"visual": f"figure-{index}", "text": f"figure-{index}-text"}
        if checkpoint:
            for mode in modes:
                cached = checkpoint.get(stages[mode], inputs)
                if cached and cached != figure.caption and re.search(r"[一-鿿]", cached):
                    figure.explanation, figure.explanation_basis = cached, mode
                    return
        for mode in modes:
            stage = stages[mode]
            task_checkpoint()
            try:
                with request_stage(stage):
                    if mode == "visual":
                        options = {"role": "experiment", "context": context} if experiment else {}
                        text = self.llm.describe_figure(figure.path, paper.title, paper.abstract, figure.caption, **options)
                    else:
                        guidance = (
                            "按 `- **在比什么**`、`- **主要结果**`、`- **原文补充与边界**` 3 条短要点说明实验条件、比较对象、作者报告的结果及其适用范围。"
                            if experiment
                            else "按 `- **一句话看懂**`、`- **核心流程**`、`- **重点抓住**` 3 条短要点说明方法图的输入、步骤和输出。"
                        )
                        text = self.llm.chat(
                            "你是论文图示讲解助手。仅依据提供的原文，不猜测。",
                            f"论文：{paper.title}\n摘要：{paper.abstract[:1200]}\n原始 caption：{figure.caption}"
                            f"\n原文上下文：{context}\n请用简洁中文{guidance}每条 1–2 句短话，不要描述未看到的曲线或图像。",
                        )
                text = text.strip()
                if not text or text == figure.caption or not re.search(r"[一-鿿]", text):
                    raise ValueError("missing Chinese figure reading")
            except (CheckpointWriteError, ModelBudgetExceeded):
                raise
            except Exception as exc:
                if mode == modes[-1]:
                    task_warning("LLM 图片解读", f"图示解读未完成，已保留原文图注（{type(exc).__name__}）。")
                continue
            figure.explanation, figure.explanation_basis = text, mode
            if checkpoint:
                checkpoint.put(stage, inputs, text)
            return

    @staticmethod
    def _normalize_title(report: str, paper_title: str) -> str:
        """Replace a literal prompt placeholder with the verified paper title."""
        lines = report.splitlines()
        for index, line in enumerate(lines):
            if line.strip() == "# 原始英文标题":
                lines[index] = f"# {paper_title}"
                break
        return "\n".join(lines)

    def _chunks(self, text: str) -> list[str]:
        # The configured size is a prose target. A source table and its caption
        # are an atomic unit, even when larger: a bare continuation loses the
        # schema and can turn available cells into extraction placeholders.
        size = max(4000, self.config.max_chunk_chars)
        table_ranges = []
        for match in re.finditer(r"(?m)^\|[^\n]*(?:\n\|[^\n]*)+\n?", text):
            start = match.start()
            prefix = text[:start].rstrip()
            paragraph_start = prefix.rfind("\n\n") + 2
            if re.match(r"(?:#{1,6}\s*)?(?:Table\s+\d+|表\s*\d+)\s*[:：.]", prefix[paragraph_start:], re.I):
                start = paragraph_start
            table_ranges.append((start, match.end()))
        chunks: list[str] = []
        cursor = 0
        while cursor < len(text):
            end = min(cursor + size, len(text))
            if end < len(text):
                boundary = text.rfind("\n\n", cursor + size // 2, end)
                if boundary > cursor:
                    end = boundary
            for start, finish in table_ranges:
                if start <= end < finish and end > start:
                    end = start if start > cursor else finish
                    break
            chunks.append(text[cursor:end])
            cursor = end
        return chunks or [""]

    def analysis_inputs(self, parsed: ParsedPaper) -> tuple[list[str], list[list[dict]], dict]:
        """Return the exact bounded call plan, also used by live request budgets."""
        chunks = self._chunks(parsed.text)
        try:
            spans = source_spans(parsed)
            banks = span_batches(spans, len(chunks))
        except Exception:
            spans, banks = {}, [[] for _ in chunks]
        for chunk, bank in zip(chunks, banks):
            table_pages = set(self._table_pages(parsed, chunk))
            present = {span['source_id'] for span in bank}
            bank.extend(span for key, span in spans.items()
                        if span['page'] in table_pages and key not in present)
            # References share existing writing calls and a bounded context;
            # they must not force extra chunks or an oversized model request.
            limit = max(4000, min(self.config.max_chunk_chars, 16000))
            retained, size = [], 0
            for span in sorted(bank, key=lambda s: s['page'] not in table_pages):
                if size + len(span['quote']) <= limit:
                    retained.append(span)
                    size += len(span['quote'])
            bank[:] = retained
        return chunks, banks, spans

    @staticmethod
    def _table_pages(parsed: ParsedPaper, chunk: str) -> list[int]:
        # Only captions, not a prose mention of a table, bind parser text to
        # physical pages. More than one table can share a source page.
        numbers = {int(match[1]) for match in re.finditer(
            r"(?im)^(?:#{1,6}\s*)?Table\s+(\d+)\s*[:：.]", chunk)}
        try:
            return sorted({item['page'] for item in source_table_inventory(parsed)
                           if item['number'] in numbers})
        except Exception:
            return []

    def _metadata_text(self, paper: Paper, metadata: VerifiedMetadata) -> str:
        authors = "; ".join(
            f"{author.name} ({', '.join(author.affiliations) if author.affiliations else '机构未核实'})"
            for author in (paper.authors or metadata.authors)
        )
        return f"""- 标题：{metadata.title or paper.title}
- 作者与机构：{authors}
- arXiv ID：{paper.arxiv_id}
- arXiv 修订版：{paper.version if paper.version is not None else '未核实'}
- arXiv 类别：{', '.join(paper.categories) or paper.primary_category or '未核实'}
- 发现来源：{paper.source_label}
- 摘要类型：{"完整摘要" if paper.abstract_kind == "full" else "摘要预览（待补全）"}
- arXiv 首发：{paper.published.date().isoformat() if paper.published else '未核实'}
- arXiv 修订：{paper.updated.date().isoformat() if paper.updated else '未核实'}
- 会议/期刊：{metadata.venue or '未核实'}
- 会议状态：{metadata.venue_status}
- 正式发表日期：{metadata.publication_date or '未核实'}
- DOI：{metadata.doi or '未核实'}
- 引用数：{metadata.citation_count if metadata.citation_count is not None else '未核实'}
- 元数据来源：{', '.join(metadata.sources)}
- 冲突：{'；'.join(metadata.conflicts) if metadata.conflicts else '无已知冲突'}
- arXiv：{paper.abs_url}"""

    def _extractive_report(
        self,
        paper: Paper,
        metadata: VerifiedMetadata,
        main_figure: FigureCandidate | list[FigureCandidate] | None,
    ) -> str:
        authors = "、".join(author.name for author in (paper.authors or metadata.authors))
        affiliations = sorted({aff for author in metadata.authors for aff in author.affiliations})
        return f"""# {paper.title}

> 当前未配置 LLM 或未取得全文；以下是可核验的元数据与摘要级报告，不代表完整深度阅读。

| 字段 | 内容 |
|---|---|
| 作者 | {authors} |
| 作者机构 | {'；'.join(affiliations) if affiliations else '未核实'} |
| arXiv 类别 | {', '.join(paper.categories)} |
| 发现来源 | {paper.source_label} |
| 摘要类型 | {'完整摘要' if paper.abstract_kind == 'full' else '摘要预览（待补全）'} |
| arXiv 首次公开 | {paper.published.date().isoformat() if paper.published else '未核实'} |
| arXiv 最近修订 | {paper.updated.date().isoformat() if paper.updated else '未核实'} |
| 会议或期刊 | {metadata.venue or '未核实'} |
| 状态 | {metadata.venue_status} |
| 正式发表日期 | {metadata.publication_date or '未核实'} |
| DOI | {metadata.doi or '未核实'} |
| 链接 | {metadata_link(paper.abs_url)} |
| 元数据来源 | {', '.join(metadata.sources)} |

## 摘要级主要内容

{normalize_space(paper.abstract)}

## 推荐理由

{paper.recommendation_reason or '依据类别、关键词与发布时间完成自动预筛。'}

## 核心方法

当前为摘要级报告，论文的完整方法机制需要取得全文后进一步核实。

## 局限性

- 作者明确陈述：需要配置 LLM 并完成全文分析后提取。
- 分析者推断：当前只有摘要信息，不适合据此判断完整方法和实验局限。
"""
