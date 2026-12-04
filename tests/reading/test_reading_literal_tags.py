from bs4 import BeautifulSoup
import pytest

from paperloom.reading.reading_chat import ReadingService


@pytest.mark.parametrize('literal', ['`<path>`', '<path>'])
def test_reading_preserves_svg_tag_names(tmp_path, literal):
    service = ReadingService(tmp_path, None)
    sid = 'a' * 32
    text = f'原生 SVG 的 {literal} 较少（平均约 4 个）。'
    service.save({'id': sid, 'references': [], 'messages': [{
        'role': 'assistant', 'status': 'completed', 'text': text,
        'citations': [],
    }]})
    message = service.present(sid)['messages'][0]
    tree = BeautifulSoup(message['html'], 'html.parser')
    assert '<path>' in tree.get_text()
    assert not tree.find('path')
    assert message['text'] == text
    if literal.startswith('`'):
        assert tree.code.get_text() == '<path>'


def test_reading_literal_html_keeps_code_math_and_verified_citations(tmp_path):
    service = ReadingService(tmp_path, None)
    sid = 'b' * 32
    source = service.folder / 'sources' / 'paper.pdf'
    source.parent.mkdir()
    source.touch()
    text = ('```xml\n<path d="M 0 0"/>\n<!-- [docs](https://example.org) -->\n```\n\n'
            '比较 $a < b > c$。\n\n'
            '<script>alert(1)</script><img src="https://example.com/tracker">\n\n'
            '<a href="https://example.com">伪造引用</a> '
            '<https://example.com> [伪造链接](https://example.com) '
            '[引用式链接][remote] 和 ![图][remote]\n\n[remote]: https://example.com/tracker\n\n'
            '[[来源:verified]]')
    service.save({'id': sid, 'references': [], 'messages': [{
        'role': 'assistant', 'status': 'completed', 'text': text,
        'citations': [{'id': 'verified', 'source_id': 'paper', 'page': 6,
                      'url': '/source/paper#page=6'}],
    }]})
    tree = BeautifulSoup(service.present(sid)['messages'][0]['html'], 'html.parser')
    assert tree.pre.code.get_text().strip() == '<path d="M 0 0"/>\n<!-- [docs](https://example.org) -->'
    assert tree.select_one('.math-inline').get_text() == 'a < b > c'
    assert not tree.select('script, img, path')
    assert [(a.get_text(), a['href']) for a in tree.select('a[href]')] == [
        ('第6页', '/source/paper#page=6')]


@pytest.mark.parametrize('bar', ['|', r'\|'])
def test_saved_answer_typesets_bare_math_in_chinese_prose_and_tables(tmp_path, bar):
    service = ReadingService(tmp_path, None)
    sid = 'c' * 32
    text = r"""策略价值 **Q^π(s,a)**，迭代 π → G(π) → G(G(π)) → …。

| 算子 | 定义 |
|---|---|
| T^π | (T^π V)(s) = Σ_a π(a\|s) Σ_{s'} p(s'\|s,a)[r + γV(s')] |

显式公式 $x_i$。代码 `Q^π`，变量名 policy_value。

~~~python
Q_A = 2
~~~
"""
    text = text.replace(r'\|', bar)
    service.save({'id': sid, 'references': [], 'messages': [{
        'role': 'assistant', 'status': 'completed', 'text': text, 'citations': []}]})
    message = service.present(sid)['messages'][0]
    tree = BeautifulSoup(message['html'], 'html.parser')
    assert tree.select_one('strong .math-inline').text == 'Q^π(s,a)'
    assert len(tree.select('td')) == 2
    assert tree.select('td .math-inline')[1].text.count(r'\sum') == 2
    assert tree.select('td .math-inline')[1].text.count(r'\mid') == 2
    assert any(r'\to' in span.text for span in tree.select('p .math-inline'))
    assert any(span.text == 'x_i' for span in tree.select('p .math-inline'))
    assert not tree.select('code .math-inline, .math-inline .math-inline')
    assert tree.select_one('pre code').text == 'Q_A = 2\n'
    assert 'policy_value' in tree.get_text() and message['text'] == text


def test_incomplete_table_does_not_hide_reading_session(tmp_path):
    service = ReadingService(tmp_path, None)
    sid = 'd' * 32
    text = '| A | B |\n|---|---|\n| x | y | z |'
    service.save({'id': sid, 'references': [], 'messages': [{
        'role': 'assistant', 'status': 'running', 'text': text, 'citations': []}]})
    message = service.present(sid)['messages'][0]
    assert message['text'] == text and not message['html']
