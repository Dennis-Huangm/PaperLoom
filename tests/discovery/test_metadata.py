from datetime import datetime, timezone
from contextlib import contextmanager, nullcontext

from paperloom.config import MetadataConfig
from paperloom.discovery.metadata import MetadataVerifier, declared_venue_from_comment
from paperloom.papers.models import Author, Paper, VerifiedMetadata


def _paper() -> Paper:
    now = datetime.now(timezone.utc)
    return Paper(
        arxiv_id="2407.05600",
        title="GenArtist",
        authors=[Author("A")],
        abstract="",
        categories=["cs.CV"],
        primary_category="cs.CV",
        published=now,
        updated=now,
        abs_url="https://arxiv.org/abs/2407.05600",
        pdf_url="https://arxiv.org/pdf/2407.05600",
    )


def test_openalex_arxiv_repository_is_not_a_verified_venue() -> None:
    now = datetime.now(timezone.utc)
    paper = Paper(
        arxiv_id="2608.00001",
        title="Example",
        authors=[Author("A")],
        abstract="",
        categories=["cs.CV"],
        primary_category="cs.CV",
        published=now,
        updated=now,
        abs_url="https://arxiv.org/abs/2608.00001",
        pdf_url="https://arxiv.org/pdf/2608.00001",
    )
    result = VerifiedMetadata(title=paper.title)
    item = {
        "title": paper.title,
        "publication_date": "2026-08-01",
        "doi": "https://doi.org/10.48550/arxiv.2608.00001",
        "primary_location": {
            "source": {"display_name": "arXiv (Cornell University)", "type": "repository"}
        },
        "authorships": [],
    }
    MetadataVerifier(MetadataConfig())._merge_openalex(result, item, paper)
    assert result.venue is None
    assert result.venue_status == "unverified"
    assert result.publication_date is None
    assert result.doi is None


def test_declared_venue_from_arxiv_comment() -> None:
    assert declared_venue_from_comment("NeurIPS 2024 Spotlight") == "NeurIPS 2024 Spotlight"
    assert (
        declared_venue_from_comment("Accepted to ACM Transactions on Graphics (SIGGRAPH 2025)")
        == "ACM Transactions on Graphics (SIGGRAPH 2025)"
    )
    assert declared_venue_from_comment("Project page: https://example.com") is None


def test_semantic_scholar_retries_429_and_honors_retry_after(monkeypatch) -> None:
    class Response:
        def __init__(self, status_code, payload=None, headers=None):
            self.status_code = status_code
            self._payload = payload or {}
            self.headers = headers or {}

        def json(self):
            return self._payload

    class Client:
        def __init__(self):
            self.responses = [
                Response(429, headers={"Retry-After": "2"}),
                Response(200, {"title": "GenArtist"}),
            ]
            self.calls = 0

        def get(self, *args, **kwargs):
            response = self.responses[self.calls]
            self.calls += 1
            return response

    verifier = MetadataVerifier(
        MetadataConfig(semantic_scholar_min_interval=1.1, semantic_scholar_max_retries=3)
    )
    verifier.client = Client()
    monkeypatch.setattr(
        "paperloom.discovery.metadata.shared_rate_limit", lambda *_args: nullcontext()
    )
    sleeps = []
    monkeypatch.setattr("paperloom.discovery.metadata.defer_rate_limit", lambda *_: None)
    monkeypatch.setattr("paperloom.discovery.metadata.time.sleep", sleeps.append)

    result = verifier._semantic_scholar(_paper())

    assert result == {"title": "GenArtist"}
    assert verifier.client.calls == 2
    assert sleeps == [2.0]


def test_semantic_scholar_uses_shared_rate_limit(monkeypatch) -> None:
    class Response:
        status_code = 200
        headers = {}

        @staticmethod
        def json():
            return {"title": "GenArtist"}

    class Client:
        @staticmethod
        def get(*args, **kwargs):
            return Response()

    slots = []

    @contextmanager
    def fake_slot(key, minimum):
        slots.append((key, minimum))
        yield

    verifier = MetadataVerifier(MetadataConfig(semantic_scholar_min_interval=1.1))
    verifier.client = Client()
    monkeypatch.setattr("paperloom.discovery.metadata.shared_rate_limit", fake_slot)

    verifier._semantic_scholar(_paper())

    assert slots == [("semantic-scholar", 1.1)]


def test_author_identity_beats_same_title_and_more_citations():
    import httpx
    paper = _paper()
    paper.authors = [Author('Diederik P Kingma'), Author('Max Welling')]
    def candidate(names):
        return dict(title=paper.title, authorships=[{'author': {'display_name': n}} for n in names])
    wrong = candidate(['Other Author'])
    right = candidate(['Diederik P. Kingma', 'Max Welling'])
    service = MetadataVerifier(MetadataConfig())
    service.client.close()
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={'results':[wrong, right]}))) as client:
        service.client = client
        assert service._openalex(paper) == right
        paper.authors = [Author('Another Person')]
        assert service._openalex(paper) is None


def test_conflicting_formal_dates_stay_pending_without_publisher_confirmation():
    source = _paper()
    result = VerifiedMetadata(title=source.title, venue='Conference', publication_date='2025-01-01')
    verifier = MetadataVerifier(MetadataConfig())
    try:
        verifier._merge_semantic(result, {'title': source.title, 'venue': 'Conference',
                                         'publicationDate': '2025-10-27'}, source)
    finally:
        verifier.client.close()
    assert result.publication_date is None and result.venue == 'Conference'
    assert any('日期来源冲突' in note for note in result.conflicts)


def test_semantic_record_for_different_arxiv_id_is_discarded_entirely():
    source = _paper()
    result = VerifiedMetadata(title=source.title)
    verifier = MetadataVerifier(MetadataConfig())
    try:
        verifier._merge_semantic(result, {'title': source.title, 'venue': 'Other paper',
                                         'externalIds': {'ArXiv': '1312.6114'}}, source)
    finally:
        verifier.client.close()
    assert not result.venue and not result.sources


def test_cvpr_proceedings_duplicate_name_agrees_with_short_venue():
    source = _paper()
    full = "IEEE Computer Society Conference on Computer Vision and Pattern Recognition/Proceedings"
    result = VerifiedMetadata(title=source.title, venue=full + " - " + full)
    verifier = MetadataVerifier(MetadataConfig())
    try:
        verifier._merge_semantic(result, {"title": source.title, "venue": "Computer Vision and Pattern Recognition"}, source)
    finally:
        verifier.client.close()
    assert not result.conflicts and result.venue_status == "verified_metadata"


def test_conference_aliases_are_exact_and_respect_editions_and_workshops():
    from paperloom.discovery.metadata import _same_venue
    for short, long in [
        ("CVPR", "Proceedings of the IEEE/CVF Conference on Computer Vision and Pattern Recognition (CVPR)"),
        ("ICCV 2025", "2025 IEEE/CVF International Conference on Computer Vision (ICCV)"),
        ("ECCV", "European Conference on Computer Vision"),
        ("NeurIPS", "Advances in Neural Information Processing Systems"),
        ("NIPS", "NeurIPS"),
        ("ICLR", "International Conference on Learning Representations"),
        ("ICML", "International Conference on Machine Learning"),
    ]:
        assert _same_venue(short, long)
        assert not _same_venue(short, long + " Workshops")
    assert not _same_venue("CVPR 2025", "Computer Vision and Pattern Recognition 2026")
    assert not _same_venue("CVPR", "ICCV")
    assert not _same_venue("CVPR", "CVPRW")


def test_venue_aliases_do_not_hide_conflicting_year_fields(monkeypatch):
    source = _paper()
    verifier = MetadataVerifier(MetadataConfig())
    monkeypatch.setattr(verifier, "_openalex", lambda _: {
        "title": source.title, "publication_year": 2024,
        "primary_location": {"source": {"display_name": "CVPR"}},
    })
    monkeypatch.setattr(verifier, "_semantic_scholar", lambda _: {
        "title": source.title, "venue": "Computer Vision and Pattern Recognition", "year": 2025,
    })
    with verifier.client:
        result = verifier.verify(source)
    assert not result.publication_date
    assert any("日期来源冲突" in note and "2024" in note and "2025" in note for note in result.conflicts)


def test_crossref_resolves_venue_without_erasing_the_workshop_discrepancy(monkeypatch):
    import httpx

    source = _paper()
    source.authors = [Author("Ada Example")]
    source.doi = "10.1234/example"
    verifier = MetadataVerifier(MetadataConfig())
    monkeypatch.setattr(verifier, "_openalex", lambda _: {
        "title": source.title, "primary_location": {"source": {"display_name": "CVPR Workshops"}},
    })
    monkeypatch.setattr(verifier, "_semantic_scholar", lambda _: {"title": source.title, "venue": "CVPR"})
    monkeypatch.setattr(verifier.client, "get", lambda url: httpx.Response(200, json={"message": {
        "title": [source.title], "DOI": source.doi, "container-title": ["CVPR Workshops"],
        "author": [{"given": "Ada", "family": "Example"}],
    }}))
    with verifier.client:
        result = verifier.verify(source)
    assert result.venue == "CVPR Workshops" and result.venue_status == "verified_metadata"
    assert any("会议/期刊来源冲突" in note and "Crossref" in note for note in result.conflicts)
