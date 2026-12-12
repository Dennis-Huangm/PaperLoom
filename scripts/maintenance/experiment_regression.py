"""Repeat the two prose stages on pinned local papers, never the user's report library.

Without --live, only replay recordings and require matching prompts. With --live,
write into a NEW directory and send each selected paper to the configured model.
No figures, publication, delivery, external retrieval or semantic scoring.
"""
from __future__ import annotations

import argparse
from dataclasses import replace
import hashlib
import re
from pathlib import Path
from time import monotonic

from paperloom.config import load_config
from paperloom.papers.models import Author, Paper, VerifiedMetadata
from paperloom.reports.report_citations import attach_citations
from paperloom.reports.report_figures import figure_cues
from paperloom.reports.report_publication import saved_figures
from paperloom.reports.report_revision import _source_text
from paperloom.reports.synthesis import ReportSynthesis
from paperloom.reports.tables import ReportTables
from paperloom.runtime.model_access.llm import LLMClient, ModelResponse
from paperloom.runtime.model_access.settings import load_dotenv
from paperloom.sources.source_spans import ID_TOKEN, SourceMaterial
from paperloom.utils import read_json, write_json


# These are input pins and review questions, not prompt hints or scoring rules.
CASES = {
    '2610.39352': (1, '2ca168a6e630a15cbd0cd628ca22035692dd293d1000e4856a7b6a3eb3b1a05a', 7,
                   'p4 父参考分与三个候选；p6/11 95% 与 99.8%；p11/12 select 与 Test、每骨干五轮。'),
    '2506.15903': (1, 'e4694a991accffaecaaa90b3f9092db456c0f5917ef1f440313db6214f2854a2', 2,
                   'p2 样本划分；p3 三个模型同场排名，不能把第一名当作另设的参考组；'
                   'p4 不编辑与全白图才是两项基线，不编辑的相似度与 GPT-4o mini 的 MSE 优势分开。'),
    '1312.6114': (11, 'bdcb63b79ed88f64f8ee2d43a721930d01dde5441a4dba20ecaa2342b34e017c', 0,
                  'p7–8 下界 500/200 隐藏单元与估计边际似然 100 隐藏单元、3 个潜变量；p10 二维可视化。'),
}


class RecordingGateway:
    def __init__(self, directory, client):
        self.directory = directory
        self.client = client
        self.used = set()

    def complete(self, request, *, on_attempt=None):
        role = request.role
        if role not in {'extraction', 'table_org', 'writing', 'review'} or role in self.used:
            raise ValueError(f'Unexpected repeated or unsupported stage: {role}')
        folder = self.directory / ('new' if role == 'writing' else role)
        prompts = {'system.txt': request.system, 'prompt.txt': request.user}
        if self.client is None:
            for name, content in prompts.items():
                if (folder / name).read_text('utf8') != content:
                    raise ValueError(f'{role}: {name} changed; refusing stale replay')
            response = ModelResponse((folder / 'raw.md').read_text('utf8'), 'stop')
        else:
            folder.mkdir()
            for name, content in prompts.items():
                (folder / name).write_text(content, encoding='utf8')
            attempts = []

            def observe(event):
                if event.get('event') == 'finished':
                    attempts.append({key: event[key] for key in (
                        'attempt', 'elapsed_seconds', 'first_event_seconds', 'first_content_seconds',
                        'outcome', 'prompt_tokens',
                        'completion_tokens', 'reasoning_tokens'
                    ) if key in event})
                if on_attempt:
                    on_attempt(event)

            start = monotonic()
            try:
                response = self.client.complete(replace(request, retry_on_error=False), on_attempt=observe)
            finally:
                write_json(folder / 'metrics.json', {
                    'role': role, 'elapsed': round(monotonic() - start, 3), 'attempts': attempts,
                })
            (folder / 'raw.md').write_text(response.text, encoding='utf8')
        if role == 'review' and (response.finish_reason != 'stop' or not request.accept(response.text)):
            raise ValueError('Invalid review recording')
        self.used.add(role)
        return response


def run_case(library, recordings, arxiv_id, client, *, review=False):
    version, digest, table_count, question = CASES[arxiv_id]
    folders = sorted(library.glob(f'20*/reports/{arxiv_id}-v{version}-*'), reverse=True)
    folder = next((p for p in folders if (p / 'metadata.json').is_file() and (p / 'paper.pdf').is_file()
                   and hashlib.sha256((p / 'paper.pdf').read_bytes()).hexdigest() == digest), None)
    if not folder:
        raise FileNotFoundError(f'No matching local PDF for {arxiv_id}v{version}')
    metadata = read_json(folder / 'metadata.json')
    paper = Paper.from_dict(metadata['paper'])
    data = dict(metadata.get('verified') or {})
    data['authors'] = [Author(**author) for author in data.get('authors', [])]
    verified = VerifiedMetadata(**data)
    parsed = _source_text(folder)
    if not parsed or paper.arxiv_id != arxiv_id or paper.version != version:
        raise ValueError(f'Invalid paper metadata or PDF: {folder}')
    material = SourceMaterial.build(parsed)
    if len(material.shards) != 1:
        raise ValueError('These pinned cases require a single extraction shard')
    cues = figure_cues(saved_figures(folder, 'method')[1] + saved_figures(folder, 'experiment')[1])
    out = recordings / arxiv_id
    if client is not None:
        out.mkdir()
    gateway = RecordingGateway(out, client)
    synthesis = ReportSynthesis(gateway, workers=1)
    dossier = synthesis.extract_dossier(paper, verified, material, parsed, figure_cues=cues)
    result = synthesis.write_report(dossier, paper, metadata=verified, figure_cues=cues,
                                    parsed=parsed, allow_fallback=False, review=review)
    # Production can still deliver the original draft if review fails. QA may not
    # report a successful review when its recording is missing or stale.
    if review and 'review' not in gateway.used:
        raise ValueError(f'{arxiv_id}: review missing, failed or stale')
    artifacts = {'dossier.md': dossier.markdown, 'new/report-draft.md': result.draft}
    if client is not None:
        for name, text in artifacts.items():
            (out / name).write_text(text, encoding='utf8')
        write_json(out / 'tables.json', dossier.tables.to_dict())
    elif (any((out / name).read_text('utf8') != text for name, text in artifacts.items())
          or ReportTables.from_dict(read_json(out / 'tables.json')) != dossier.tables):
        raise ValueError(f'{arxiv_id}: replay differs from stored dossier, tables or draft')
    _, evidence = attach_citations(result.draft, parsed, pdf_available=True, full_report=True)
    numbers = [t.number for t in dossier.tables.tables]
    print(arxiv_id, 'accepted:', result.accepted, 'tables:', numbers, 'records:', dossier.markdown.count('【条件】'),
          'IDs:', len(ID_TOKEN.findall(result.draft)), 'locations:', evidence['validated_citations'])
    print('人工复核：', question)
    unresolved = re.findall(r'\[\[(?:证据ID:)?(?:P\d+-S\d+|R\d+)', dossier.markdown + result.draft)
    if unresolved:
        print('未解析的短锚点：', len(unresolved))
    return (result.accepted and not unresolved and numbers == list(range(1, table_count + 1))
            and '【条件】' in dossier.markdown and evidence['validated_citations'] > 0
            and not evidence.get('rejected_citations'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('recordings', type=Path)
    parser.add_argument('--library', type=Path, default=Path('run'))
    parser.add_argument('--paper', choices=CASES)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--review', action='store_true', help='Include the independent post-writing review')
    args = parser.parse_args()
    client = None
    if args.live:
        if args.recordings.resolve().is_relative_to(args.library.resolve()):
            parser.error('Use an output directory outside the report library')
        args.recordings.mkdir(parents=True, exist_ok=False)
        load_dotenv(Path('.env'))
        client = LLMClient(load_config(Path('config.yaml')).llm)
    try:
        cases = [args.paper] if args.paper else CASES
        checks = [run_case(args.library, args.recordings, key, client, review=args.review)
                  for key in cases]
        return 0 if all(checks) else 1
    finally:
        if client is not None:
            client.close()


if __name__ == '__main__':
    raise SystemExit(main())
