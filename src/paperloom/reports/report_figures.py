"""Experiment figure slots keep illustrations beside the discussion that owns them."""
from __future__ import annotations

from dataclasses import dataclass, replace
from html import escape
from pathlib import Path
import re
from typing import Literal

from ..papers.models import FigureCandidate, Paper, ParsedPaper
from ..runtime.jobs.task_runtime import task_checkpoint, task_warning
from ..runtime.model_access.llm import ModelGateway, ModelRequest, VISION_MAX_TOKENS
from ..runtime.model_access.model_budget import ModelBudgetExceeded
from ..utils import normalize_space
from .report_checkpoint import CheckpointWriteError, file_digest


FIGURE_READING_VERSION = "figure-reading-v5"


def build_figure_prompt(
    paper_title: str,
    paper_abstract: str,
    caption: str,
    *,
    figure_role: Literal["method", "experiment"] = "method",
    mode: Literal["visual", "text"] = "visual",
    context: str = "",
) -> tuple[str, str]:
    """Single source of truth for 方法图解析 and 实验图解读 prompts (visual & text fallback)."""
    experiment = figure_role == "experiment"
    if mode == "text":
        guidance = (
            "按 `- **在比什么**`、`- **主要结果**`、`- **原文补充与边界**` 3 条短要点说明实验条件、比较对象、作者报告的结果及其适用范围。"
            if experiment
            else "按 `- **一句话看懂**`、`- **核心流程**`、`- **重点抓住**` 3 条短要点说明方法图的输入、步骤和输出。"
        )
        return (
            "你是论文图示讲解助手。仅依据提供的原文，不猜测。",
            f"论文：{paper_title}\n摘要：{paper_abstract[:1200]}\n原始 caption：{caption}"
            f"\n原文上下文：{context}\n请用简洁中文{guidance}每条 1–2 句短话，不要描述未看到的曲线或图像。",
        )
    if experiment:
        prompt = f"""论文标题：{paper_title}
原图注：{caption}
原文上下文：{context}
请观察完整实验图，用通俗、清晰的中文按以下 3 条要点解读（每条 1–2 句短话，不要写成一整段文字墙，不输出额外标题）：
- **在比什么**：交代实验条件、坐标轴或各子图以及比较对象；
- **图上能直接看到什么**：只写图中清晰可见的趋势与现象；多面板或多曲线时一次只比较同一面板、同一数据划分，先核对图例，保留关键单位与指标方向，不能从曲线目测编造精确数值，不要把训练与测试合并排序；
- **原文补充与边界**：区分图像本身可见事实与作者正文解释，说明结论适用范围、局限或混合流程图的补充说明；论文未明确给出的总体排名、精确差距和跨面板结论应省略。

不要猜测无法确认的细节。"""
    else:
        prompt = f"""论文标题：{paper_title}
论文摘要：{paper_abstract[:1800]}
作者原始图注（仅作为事实线索，不得翻译或照抄）：{caption}

请直接观察图片，用通俗、清爽的中文按以下 3 条要点解读（每条 1–2 句短话，不要写成一整段长文，不要逐字复述图注，不要声称看到了无法确认的细节）：
- **一句话看懂**：这张图在整体上展示什么问题或机制；
- **核心流程**：按从左到右或从上到下的顺序，说明关键模块、箭头、输入输出或对比关系如何衔接；
- **重点抓住**：读者最应该从图中记住的核心方法思想。

只输出以上 3 条要点，不要额外加总标题。"""
    return (
        "你是严谨的论文图示讲解助手，优先依据图片本身，并用面向研究者的通俗中文解释。",
        prompt,
    )


@dataclass(frozen=True, slots=True)
class FigureCue:
    """Caption and placement cue only; statically excludes vision explanations."""

    number: int
    role: Literal["method", "experiment"]
    caption: str
    section: str = ""

    @property
    def is_numbered_experiment(self) -> bool:
        return self.role == "experiment" and self.number < 10_000


def figure_cues(figures: list[FigureCandidate]) -> tuple[FigureCue, ...]:
    return tuple(
        FigureCue(
            number=figure_number(figure),
            role="experiment" if figure.role == "experiment" else "method",
            caption=figure.caption,
            section=figure.section,
        )
        for figure in figures
    )


def _valid_figure_reading(text: str, caption: str) -> bool:
    cleaned = text.strip()
    return bool(cleaned and cleaned != caption and re.search(r"[一-鿿]", cleaned))


def read_figure(
    index: int,
    paper: Paper,
    figure: FigureCandidate,
    parsed: ParsedPaper | None,
    gateway: ModelGateway,
) -> None:
    """Populate figure.explanation via ModelGateway (visual first, then text fallback)."""
    experiment = figure.role == "experiment"
    if experiment and figure.review_signature and figure.explanation:
        return
    if not experiment and _valid_figure_reading(figure.explanation, figure.caption):
        return
    context = ""
    if parsed and experiment:
        if 0 < figure.page <= len(parsed.page_texts):
            context = parsed.page_texts[figure.page - 1][:10000]
        else:
            context = "\n".join(
                page for page in parsed.page_texts if figure.caption[:30] in normalize_space(page)
            )[:10000]
    figure.explanation = ""
    figure.explanation_basis = ""
    image_salt = file_digest(figure.path) if figure.image_available and figure.path.is_file() else "missing"
    figure_role: Literal["method", "experiment"] = "experiment" if experiment else "method"
    modes: tuple[Literal["visual", "text"], ...] = ("visual", "text") if figure.image_available else ("text",)
    def _accept_reading(text: str, cap: str = figure.caption) -> bool:
        return _valid_figure_reading(text, cap)

    vision_identity = gateway.endpoint_identity("vision") if figure.image_available else None
    requests: list[tuple[Literal["visual", "text"], ModelRequest]] = []
    for mode in modes:
        stage = f"figure-{index}" if mode == "visual" else f"figure-{index}-text"
        label = f"{'图示解读' if mode == 'visual' else '图注解读'}（第 {index + 1} 张）"
        system, prompt = build_figure_prompt(
            paper.title,
            paper.abstract,
            figure.caption,
            figure_role=figure_role,
            mode=mode,
            context=context,
        )
        salt: tuple[object, ...] = (
            (FIGURE_READING_VERSION, image_salt, figure_role, mode, vision_identity)
            if mode == "text" and vision_identity is not None
            else (FIGURE_READING_VERSION, image_salt, figure_role, mode)
        )
        requests.append(
            (
                mode,
                ModelRequest(
                    role="vision" if mode == "visual" else "extraction",
                    system=system,
                    user=prompt,
                    image_path=figure.path if mode == "visual" else None,
                    max_tokens=VISION_MAX_TOKENS,
                    stage=stage,
                    label=label,
                    short_timeout=True,
                    cache_key=stage,
                    cache_salt=salt,
                    accept=_accept_reading,
                ),
            )
        )
    cached_lookup = getattr(gateway, "cached_text", None)
    if callable(cached_lookup):
        for mode, request in requests:
            hit = cached_lookup(request)
            if isinstance(hit, str) and _valid_figure_reading(hit, figure.caption):
                figure.explanation, figure.explanation_basis = hit.strip(), mode
                return
    for mode, request in requests:
        task_checkpoint()
        try:
            response = gateway.complete(request)
            if response.finish_reason != "stop":
                raise ValueError("incomplete figure reading")
            text = response.text.strip()
            if not _valid_figure_reading(text, figure.caption):
                raise ValueError("missing Chinese figure reading")
        except (CheckpointWriteError, ModelBudgetExceeded):
            raise
        except Exception as exc:
            if mode == modes[-1]:
                task_warning("LLM 图片解读", f"图示解读未完成，已保留原文图注（{type(exc).__name__}）。")
            continue
        figure.explanation, figure.explanation_basis = text, mode
        return


def figure_number(figure: FigureCandidate) -> int:
    match = re.match(r"(?:Figure|Fig\.?)\s*(\d+)", figure.caption, re.I)
    return int(match.group(1)) if match else 10_000 + figure.page


def merge_report_figures(
    pdf_figures: list[FigureCandidate], html_figures: list[FigureCandidate],
) -> list[FigureCandidate]:
    by_number = {figure_number(figure): figure for figure in pdf_figures}
    for html in html_figures:
        number = figure_number(html)
        pdf = by_number.get(number)
        if pdf is None:
            by_number[number] = html
            continue
        # A float can sit under different headings across versions of the layout.
        # Keep experiment attribution independently of the selected image.
        location = html if html.role == "experiment" and pdf.role != "experiment" else pdf
        image = html if html.image_available and not _crop_is_sharper(pdf, html) else pdf
        by_number[number] = replace(image, page=pdf.page, role=location.role, section=location.section)
    return [by_number[number] for number in sorted(by_number)]


def _crop_is_sharper(pdf: FigureCandidate, html: FigureCandidate) -> bool:
    """True when arXiv HTML only offers a thumbnail and the PDF crop shows the same figure.

    arXiv's HTML conversion sometimes rasterises a figure at a few hundred pixels, which
    blurs once the report scales it to the page width. PDF crops are drawn at about 1920
    pixels. A crop whose shape differs from the HTML image probably missed part of the
    figure, so the complete HTML image is kept then.
    """
    if not pdf.image_available:
        return False
    html_size, crop_size = raster_size(html.path), raster_size(pdf.path)
    if html_size is None or crop_size is None or 0 in html_size or 0 in crop_size:
        return False
    if 2 * max(html_size) > max(crop_size):
        return False
    shape = (html_size[0] / html_size[1]) / (crop_size[0] / crop_size[1])
    return abs(shape - 1) <= 0.1


_JPEG_FRAMES = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def raster_size(path: Path) -> tuple[int, int] | None:
    """Width and height of a PNG or JPEG from its header, without decoding the pixels."""
    try:
        with open(path, "rb") as file:
            head = file.read(24)
            if head.startswith(b"\x89PNG\r\n\x1a\n") and head[12:16] == b"IHDR":
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if not head.startswith(b"\xff\xd8"):
                return None
            file.seek(2)
            while True:
                marker = file.read(2)
                if len(marker) < 2 or marker[0] != 0xFF:
                    return None
                if marker[1] in (0x01, 0xFF) or 0xD0 <= marker[1] <= 0xD7:
                    if marker[1] == 0xFF:
                        file.seek(-1, 1)
                    continue
                length = int.from_bytes(file.read(2), "big")
                if length < 2:
                    return None
                if marker[1] in _JPEG_FRAMES:
                    frame = file.read(5)
                    if len(frame) < 5:
                        return None
                    return int.from_bytes(frame[3:5], "big"), int.from_bytes(frame[1:3], "big")
                file.seek(length - 2, 1)
    except OSError:
        return None


def experiment_material(figures: list[FigureCandidate]) -> str:
    """Give the writer placement cues. Detailed readings belong to the figure block."""
    return "\n\n".join(
        f"图 {figure_number(f)}（{f.section}）：{f.caption[:700]}"
        for f in figures if f.role == "experiment"
    ) or "无实验图材料。"


EXPERIMENT_GROUP = re.compile(
    r"(?m)^:::实验图组[ \t]+(?P<numbers>\d+(?:[ \t,，、]+\d+)*)[ \t]*\r?\n"
    r"(?P<fields>(?:(?!^:::|^#{1,6} )[^\n]*\n)*)^:::[ \t]*\r?$"
)


def expand_experiment_groups(report: str, figures: list[FigureCandidate]) -> str:
    """Project figure groups to slots and one optional cross-figure finding."""
    known = {figure_number(f) for f in figures if f.role == "experiment"}
    if not known:
        return report

    def expand(match: re.Match) -> str:
        numbers = list(dict.fromkeys(int(n) for n in re.findall(r"\d+", match["numbers"])))
        numbers = [n for n in numbers if n in known]
        blocks = [f"[[实验图:figure-{n}]]" for n in numbers]
        if len(numbers) > 1:
            finding = re.search(r"(?m)^共同结论[：:][ \t]*(\S[^\n]*)$", match["fields"])
            if finding:
                members = ",".join(map(str, numbers))
                blocks.append(f"<!-- experiment-finding:{members} -->\n\n{finding[1].strip()}\n\n<!-- /experiment-finding -->")
        return "\n\n".join(blocks)

    return EXPERIMENT_GROUP.sub(expand, report)


def figure_reading(figure: FigureCandidate) -> list[str]:
    parts = []
    if figure.explanation and figure.explanation != figure.caption and re.search(r"[一-鿿]", figure.explanation):
        if figure.explanation_basis == "text":
            parts.append("以下解读仅依据原文图注及正文。")
        parts.append(figure.explanation)
    else:
        parts.append("中文解读暂不可用。")
        if figure.caption:
            parts.append(f"<details><summary>原文图注</summary><p>{escape(figure.caption)}</p></details>")
    return parts


def experiment_block(figure: FigureCandidate, number: int, *, pdf_url: str = "paper.pdf") -> str:
    parts = [f"<!-- experiment-figure:{number} -->", f"#### Figure {number}"]
    if figure.image_available:
        parts.append(f"![论文实验图 Figure {number}]({figure.path.name})")
    else:
        parts.append("原图未能提取。")
    parts.extend(figure_reading(figure))
    source = (f"[查看原文第 {figure.page} 页]({pdf_url}#page={figure.page})" if figure.page > 0
              else f"[查看论文原文]({pdf_url})")
    parts.extend([source, "<!-- /experiment-figure -->"])
    return "\n\n".join(parts)


def render_experiment_figures(report: str, figures: list[FigureCandidate]) -> str:
    figures = [f for f in figures if f.role == "experiment"]
    if not figures:
        return report
    # Restore owned blocks to slots before rendering again; prose stays untouched.
    report = re.sub(
        r"(?s)<!-- experiment-figure:(\d+) -->.*?<!-- /experiment-figure -->",
        lambda m: f"[[实验图:figure-{m[1]}]]", report,
    )
    for figure in figures:
        number = figure_number(figure)
        slot = f"[[实验图:figure-{number}]]"
        # A bare label directly above its own slot is the renderer's heading.
        report = re.sub(
            rf"(?im)^#{{3,6}}[ \t]+(?:Figure|Fig\.?|图)[ \t]*{number}[ \t]*\n(?:[ \t]*\n)*(?={re.escape(slot)}[ \t]*$)",
            "", report,
        )
        rendered = experiment_block(figure, number)
        # Only a standalone slot in an experiment section may own the image.
        sections = list(re.finditer(r"(?m)^##\s+([^\n]+)\s*$", report))
        placed = False
        for index, heading in enumerate(sections):
            if heading[1].strip() not in ("实验设置", "关键结果"):
                continue
            end = sections[index + 1].start() if index + 1 < len(sections) else len(report)
            content = report[heading.end():end]
            match = re.search(rf"(?m)^{re.escape(slot)}[ \t]*$", content)
            if match:
                start, stop = heading.end() + match.start(), heading.end() + match.end()
                report = report[:start] + rendered + report[stop:]
                placed = True
                break
        if not placed:
            for index, heading in enumerate(sections):
                if heading[1].strip() not in ("实验设置", "关键结果"):
                    continue
                end = sections[index + 1].start() if index + 1 < len(sections) else len(report)
                content = report[heading.end():end]
                mention = re.search(rf"(?:Figure|Fig\.?)\s*{number}(?!\d)", content, re.I)
                if mention:
                    paragraph_end = content.find("\n\n", mention.end())
                    position = heading.end() + (paragraph_end if paragraph_end >= 0 else len(content))
                    report = report[:position].rstrip() + "\n\n" + rendered + "\n\n" + report[position:].lstrip()
                    placed = True
                    break
        if not placed:
            # Missing slots still retain every experiment figure and its analysis.
            target = "实验设置" if re.search(r"setup|protocol|dataset|benchmark construction", figure.section, re.I) else "关键结果"
            match = re.search(rf"(?ms)^##\s+{target}\s*\n.*?(?=^##\s+|\Z)", report)
            if match:
                report = report[:match.end()].rstrip() + "\n\n" + rendered + "\n\n" + report[match.end():]
            else:
                report = report.rstrip() + f"\n\n## {target}\n\n" + rendered + "\n"
        report = report.replace(slot, f"Figure {number}")
    return report
