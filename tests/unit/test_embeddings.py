import math

from open_context.core.embeddings import FakeEmbedder


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_fake_embedder_deterministic_normalised_and_lexical() -> None:
    e = FakeEmbedder(64)
    a, b, c = e.embed_documents(["expense policy meals", "meals expense policy", "robot lidar"])
    assert a == e.embed_documents(["expense policy meals"])[0]
    assert math.isclose(math.sqrt(sum(x * x for x in a)), 1.0, rel_tol=1e-9)
    assert _cos(a, b) > _cos(a, c)
    assert len(e.embed_query("q")) == 64
