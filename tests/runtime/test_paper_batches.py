from paperloom.runtime.model_access.paper_batches import BatchPaperIds, paper_prompt_batches


def test_batch_budget_counts_separators_and_keeps_oversized_papers_whole():
    blocks = ['a' * 2000, 'b' * 1998, 'c' * 2000, 'd' * 1999, 'e' * 4001, 'f', 'g', 'h']
    batches = paper_prompt_batches(
        range(len(blocks)), blocks.__getitem__, overhead_chars=1000, max_chars=5000, max_papers=2,
    )
    assert [[index for index, _ in batch] for batch in batches] == [[0, 1], [2], [3], [4], [5, 6], [7]]
    assert [block for batch in batches for _, block in batch] == blocks


def test_reply_ids_distinguish_revisions_within_each_batch():
    aid = '2612.00001'
    ids = BatchPaperIds([aid + 'v1', aid + 'v2'])
    assert ids.match(' arXiv: ' + aid + 'v2 ') == aid + 'v2'
    assert ids.match(aid) == ''
    assert ids.match(aid + 'v3') == ''
    assert ids.match('2612.00002') == ''
    assert BatchPaperIds([aid + 'v1', aid + 'v1']).match(aid) == aid + 'v1'
    # Model reply IDs identify the paper whose text was already sent in the prompt.
    assert BatchPaperIds([aid + 'v1']).match(aid + 'v2') == aid + 'v1'
    mixed = BatchPaperIds([aid, aid + 'v2'])
    assert mixed.match(aid) == aid
    assert mixed.match(aid + 'v2') == aid + 'v2'
    assert mixed.match(aid + 'v3') == aid
