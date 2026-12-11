import re
from paperloom.papers.models import ParsedPaper
from paperloom.sources.source_spans import SourceMaterial, exact_span, split_text_preserving_tables


def test_chunk_boundary_preserves_table_caption_headers_and_every_row():
    caption = 'Table 11: Scores by task and difficulty\n\n'
    table = '| Model | Score |\n|---|---|\n' + ''.join(f'| model-{i} | {i}.25 |\n' for i in range(170))
    text = 'Background ' * 250 + '\n\n' + caption + table + '\n\nDiscussion'
    chunks = split_text_preserving_tables(text, 4000)
    assert ''.join(chunks) == text
    assert any(caption + table in chunk for chunk in chunks)


def test_longer_than_target_table_is_an_atomic_input_without_lost_rows():
    table = 'Table 8: Results\n\n| Model | Score |\n|---|---|\n' + ''.join(
        f'| model-{i} | {i}.25 |\n' for i in range(400))
    text = 'Introduction\n\n' + table + '\n\nDiscussion'
    chunks = split_text_preserving_tables(text, 4000)
    assert ''.join(chunks) == text
    assert any(table in chunk for chunk in chunks)


def test_docling_prioritizes_both_late_table_captions_with_complete_anchors():
    prose = 'A line of earlier PDF material. ' * 260
    pages = ['Discussion mentions Table 11: a comparison. See also\nTable 12: as described below.\n' + prose,
             prose + '\nTable 11: Scores\nModel A 99.25\n' + prose,
             prose + '\nTable 12: Latency\nModel B 33.75\n' + prose]
    parsed = ParsedPaper('Table 11: Scores\n| A | 9925 |\n\nTable 12: Latency\n| B | 3375 |',
                         pages, parser='docling')
    material = SourceMaterial.build(parsed, max_shard_chars=4000)
    shard, = material.shards
    physical = shard.prompt_text.split('引用）===\n')[1]
    assert len(physical) <= 4000
    assert '99.25' in physical and '33.75' in physical
    for match in re.finditer(r'\[(P\d+-S\d+)\] ', physical):
        quote = exact_span(material.anchor_map[match[1]], parsed)['quote']
        assert physical[match.end():].startswith(quote)


def test_prose_table_mention_does_not_boost_an_unrelated_page():
    pages = ['First page prose. ' * 500, 'Table 11: Scores\nModel A 99.25']
    parsed = ParsedPaper('Discussion cites Table 11: without a caption.', pages, parser='docling')
    shard, = SourceMaterial.build(parsed, max_shard_chars=4000).shards
    assert 'First page prose.' in shard.prompt_text
    # A prose mention consumes exactly the same physical context as ordinary prose.
    control = ParsedPaper('Discussion of earlier results.', pages, parser='docling')
    ordinary, = SourceMaterial.build(control, max_shard_chars=4000).shards
    assert shard.prompt_text.split('引用）===')[1] == ordinary.prompt_text.split('引用）===')[1]
