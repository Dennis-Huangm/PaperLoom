"""Real failure shapes; deterministic and independent of local PDFs or API access."""
from paperloom.papers.models import ParsedPaper
from paperloom.sources.source_spans import SourceMaterial, exact_span


def segments(text):
    parsed = ParsedPaper(text, [text])
    material = SourceMaterial.build(parsed)
    return [exact_span(key, parsed)['quote'] for key in material.anchor_map.values()]


def test_keep_the_predicate_with_the_numbers_across_pdf_lines():
    lead = 'We measure the performance of the final model. ' * 10
    result = ('The method leads on both backbones after the first round and ends\n'
              '58.7% (SASRec) and 6.4% (HSTU) above the strongest baseline.')
    page = lead + result + ' More text describing an unrelated condition.' * 8
    quotes = segments(page)
    assert ''.join(quotes) == page
    assert any(result in q for q in quotes)


def test_chinese_sentence_endings_and_abbreviations_are_not_interchangeable():
    for lead, sentence in [('固定轮数下只统计最终的测试结果。' * 29, '两组方法的结果分别为58.7%和6.4%，\n这里仅报告验证集。'),
                           ('We report per-dataset metrics. ' * 17, 'The results of Fig. 3 vs. Fig. 4 are\nnot directly comparable.')]:
        page = lead + sentence + ' More data ' * 24
        quotes = segments(page)
        assert ''.join(quotes) == page
        assert any(sentence in q for q in quotes)


def test_extract_once_keeps_reference_separate_and_freezes_original_matrix():
    from types import SimpleNamespace

    from paperloom.papers.models import Paper, VerifiedMetadata
    from paperloom.reports.report_figures import FigureCue
    from paperloom.reports.synthesis import ReportSynthesis
    from paperloom.sources.source_spans import ID_TOKEN

    text = 'Table 1: Trial scores\nParent 0.0063. The edits score 0.0054, 0.0201 and 0.0021.'
    parsed = ParsedPaper(text, [text])
    material = SourceMaterial.build(parsed)
    paper = Paper.from_dict({'arxiv_id': 'example', 'title': 'Ranking'})
    calls = []

    def complete(request):
        calls.append(request.role)
        if request.role == 'extraction':
            assert '实验记录' in request.user
            return SimpleNamespace(text=(
                '### Table 1: Trial scores\n| Model | Score |\n|---|---|\n| Parent | 0.0063 |\n| Edit | 0.0201 |\n\n'
                '## 关键结果与审稿疑点信号\n'
                '- 实验记录：{"条件":"第一轮","参考":["Parent 0.0063"],"指标":"probe",'
                '"候选":["A 0.0054","B 0.0201","C 0.0021"],"结果":"选择 B"} [[证据ID:P1-S1]]\n'
            ))
        assert '【参考（不计入候选）】Parent 0.0063 【候选】A 0.0054；B 0.0201；C 0.0021' in request.user
        ending = request.user.split('## 成文前的最后要求')[-1]
        assert '不把第一名当对照' in ending
        assert '[[表格:table-1]]' in ending
        assert '实验图 3, 6' in ending and ':::实验图组 3\n:::' in ending
        assert ':::实验图组 1' not in ending
        body = '## 研究问题与背景\n## 核心方法\n## 实验设置\n## 关键结果\n## 局限性\n'
        assert not request.accept(body + ':::实验图组 3,6\n:::')
        assert not request.accept(body + '[[表格:table-1]]')
        assert request.accept(body + '[[表格:table-1]]\n:::实验图组 3,6\n:::')
        return SimpleNamespace(text='不完整的输出')

    synthesis = ReportSynthesis(SimpleNamespace(complete=complete))
    dossier = synthesis.extract_dossier(paper, VerifiedMetadata(), material, parsed)
    assert ID_TOKEN.findall(dossier.markdown) == [material.anchor_map['P1-S1']]
    figures = [FigureCue(1, 'method', 'Setup'), FigureCue(3, 'experiment', 'Scores'),
               FigureCue(6, 'experiment', 'Analysis')]
    result = synthesis.write_report(dossier, paper, parsed=parsed, figure_cues=figures)
    assert calls == ['extraction', 'writing', 'writing']  # An incomplete answer is asked for once more.
    assert result.used_fallback and '【条件】第一轮' in result.draft
    assert '[[表格:table-1' in result.draft
    assert ':::实验图组 3\n:::' in result.draft and ':::实验图组 6\n:::' in result.draft
    assert dossier.tables.tables[0].variants[0].rows[0].cells == ('Parent', '0.0063')


def test_records_do_not_drop_legacy_or_ambiguous_data():
    from paperloom.reports.experiment_facts import render_experiment_facts

    record = '- 实验记录：{"结果":"示例"}'
    for text in ['旧版事实：0.0063', '~~~json\n' + record + '\n~~~', '| a | ' + record + ' |',
                 '- 实验记录：{"条件":"A","候选":3}', '- 实验记录：{"参考":["X"],"未知":"Y"}',
                 '- 实验记录：{"结果":"first","结果":"second"}', '- 实验记录：{bad JSON}']:
        assert render_experiment_facts(text) == text


def test_complete_excerpt_gets_its_own_validated_id_without_changing_s1():
    from paperloom.sources.rewrite_excerpts import rewrite_excerpts
    from paperloom.sources.source_spans import ID_TOKEN, source_spans

    lead = 'The evaluation used a fixed split. ' * 12
    claim = 'A limitation is that this trend is based on a single random seed,\nnot repeated runs.'
    page = lead + claim + ' Unrelated prose.' * 30
    parsed = ParsedPaper(page, [page])
    original = source_spans(parsed)
    assert claim not in next(iter(original.values()))['quote']
    text = rewrite_excerpts(parsed, '', '')
    key, = ID_TOKEN.findall(text)
    assert claim in exact_span(key, parsed)['quote'] and claim in text
    assert source_spans(parsed) == original


def test_long_equations_and_nfkc_expansion_still_resolve_losslessly():
    text = ('ﬁ' * 200 + 'ﬃ' * 700 + ' = 0.125\n') * 2
    assert ''.join(segments(text)) == text


def test_peer_ranking_without_a_control_does_not_promote_first_place_to_reference():
    from paperloom.reports.experiment_facts import render_experiment_facts

    line = ('- 实验记录：{"条件":"三组同场人工排名","指标":"Mean rank ↓",'
            '"候选":["GPT 4.1 1.28","Llama 4 Maverick 1.54","Qwen2.5-VL 70B 1.51"],'
            '"结果":"GPT 4.1 排名第一"} [[P3-S1]]')
    rendered = render_experiment_facts(line)
    assert '【候选】GPT 4.1 1.28；Llama 4 Maverick 1.54；Qwen2.5-VL 70B 1.51' in rendered
    assert '参考' not in rendered


def test_vectoredits_keeps_metric_directions_and_two_controls():
    from paperloom.reports.experiment_facts import render_experiment_facts

    raw = (
        '- 实验记录：{"条件":"表2","指标":"CLIP ↑","参考":["no edit 0.9634","white 0.7188"],'
        '"候选":["GPT-4o mini 0.9040"],"结果":"no edit 最高"} [[证据ID:P4-S1]]\n'
        '- 实验记录：{"条件":"表2","指标":"MSE ↓","参考":["no edit 10488","white 17262"],'
        '"候选":["GPT-4o mini 8526"],"结果":"GPT-4o mini 最低"} [[证据ID:P4-S1]]\n'
    )
    clip, mse = render_experiment_facts(raw).splitlines()
    assert 'CLIP ↑' in clip and 'no edit 0.9634；white 0.7188' in clip and 'no edit 最高' in clip
    assert 'MSE ↓' in mse and '【候选】GPT-4o mini 8526' in mse and 'GPT-4o mini 最低' in mse
    assert '10488' not in clip and '0.9634' not in mse


def test_aevb_distinct_objectives_keep_separate_page_bound_evidence():
    from paperloom.reports.experiment_facts import render_experiment_facts
    from paperloom.sources.source_spans import ID_TOKEN

    pages = ['Figure 2. Lower bound: MNIST 500 and Frey Face 200 hidden units.',
             'Figure 3. Marginal likelihood: MNIST, 100 hidden units and 3 latent variables.']
    parsed = ParsedPaper('\n'.join(pages), pages)
    material = SourceMaterial.build(parsed)
    raw = (
        '- 实验记录：{"条件":"图2","指标":"下界","结果":"500/200 hidden units"} [[证据ID:P1-S1]]\n'
        '- 实验记录：{"条件":"图3","指标":"估计边际似然","结果":"100 hidden units，3 个潜变量",'
        '"边界":"高维估计不可靠"} [[证据ID:P2-S1]]\n'
    )
    note = material.resolve_citations(render_experiment_facts(raw))
    assert '【边界】高维估计不可靠' in note
    assert [exact_span(k, parsed)['quote'] for k in ID_TOKEN.findall(note)] == pages


def test_adjacent_double_short_anchors_are_resolved_only_from_the_source_map():
    from paperloom.sources.source_spans import ID_TOKEN

    pages = ['A full sentence from the first page.', 'Another sentence from a different page.']
    material = SourceMaterial.build(ParsedPaper('\n'.join(pages), pages))
    sample = '[[证据ID:P1-S1]][[P2-S1]][[P1-S1, P99-S1]][[P99-S99]]'
    resolved = material.resolve_citations(sample)
    assert ID_TOKEN.findall(resolved) == [material.anchor_map[k] for k in ('P1-S1', 'P2-S1', 'P1-S1')]
    assert 'P99-' not in resolved
    literal = '~~~\n[[P1-S1]]\n~~~\n[[P1-S1]](link) and [P2-S1](link)'
    assert material.resolve_citations(literal) == literal


def test_short_tags_cannot_point_into_an_unseen_shard():
    from paperloom.sources.source_spans import ID_TOKEN

    pages = ['An unrelated comparison. ' * 130, 'A second experiment. ' * 155]
    material = SourceMaterial.build(ParsedPaper('\n'.join(pages), pages), max_shard_chars=4000)
    first, second = material.shards
    for shard, own in [(first, 'P1-S1'), (second, 'P2-S1')]:
        note = material.resolve_citations('结果。[[P1-S1]][[证据ID:P2-S1]]', shard=shard)
        assert ID_TOKEN.findall(note) == [material.anchor_map[own]]
