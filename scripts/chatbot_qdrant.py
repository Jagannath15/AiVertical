"""Per-repo Qdrant collections for the chatbot - never one shared collection
with a repo_id filter (a missing filter there would silently leak cross-repo;
a wrong collection name here just errors)."""

_DEFAULT_BATCH_SIZE = 256


def collection_name(repo_id: str) -> str:
    return "repo__" + repo_id.replace("/", "__")


def ensure_collection(client, repo_id: str, vector_size: int) -> None:
    from qdrant_client.models import Distance, VectorParams

    name = collection_name(repo_id)
    if not client.collection_exists(name):
        client.create_collection(
            collection_name=name,
            vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
        )


def clear_collection(client, repo_id: str) -> None:
    from qdrant_client.models import FilterSelector

    client.delete(collection_name=collection_name(repo_id), points_selector=FilterSelector(filter={}))


def drop_collection(client, repo_id: str) -> None:
    name = collection_name(repo_id)
    if client.collection_exists(name):
        client.delete_collection(name)


def upsert_chunks(client, repo_id: str, chunks: list, batch_size: int = _DEFAULT_BATCH_SIZE) -> None:
    from qdrant_client.models import PointStruct

    name = collection_name(repo_id)
    for i in range(0, len(chunks), batch_size):
        batch = chunks[i:i + batch_size]
        points = [
            PointStruct(
                id=chunk["id"],
                vector=chunk["vector"],
                payload={
                    "file_path": chunk["file_path"],
                    "chunk_text": chunk["chunk_text"],
                    "repo_id": chunk.get("repo_id", repo_id),
                },
            )
            for chunk in batch
        ]
        client.upsert(collection_name=name, points=points)


def search_chunks(client, repo_id: str, vector, limit: int = 8) -> list:
    """Vector search inside ONE repo's own collection - there is no
    cross-collection search path, so a caller can only ever read the repo
    it names (and the app validates that name against the user's allowed
    set before calling this). A repo that was never indexed yields []."""
    name = collection_name(repo_id)
    if not client.collection_exists(name):
        return []
    if hasattr(vector, "tolist"):
        vector = vector.tolist()
    points = client.query_points(
        collection_name=name, query=list(vector), limit=limit, with_payload=True,
    ).points
    return [
        {
            "file_path": p.payload.get("file_path", ""),
            "chunk_text": p.payload.get("chunk_text", ""),
            "score": p.score,
        }
        for p in points
    ]
