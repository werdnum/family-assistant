"""Repository for vector storage operations."""

from typing import TYPE_CHECKING, Any

from family_assistant.storage import vector as vector_module
from family_assistant.storage.repositories.base import BaseRepository

if TYPE_CHECKING:
    from family_assistant.storage.vector import Document, DocumentRecord


class VectorRepository(BaseRepository):
    """Repository for managing vector storage operations."""

    async def init_db(self) -> None:
        """Initialize vector database components."""
        try:
            await vector_module.init_vector_db(db_context=self._db)
            self._logger.info("Vector database initialized successfully")
        except Exception as e:
            self._logger.error(f"Failed to initialize vector database: {e}")
            raise

    async def add_document(
        self,
        doc: "Document",
        # ast-grep-ignore: no-dict-any - enriched metadata has source-specific varying fields
        enriched_doc_metadata: dict[str, Any] | None = None,
    ) -> int:
        """
        Add or update a document in the vector storage.

        Args:
            doc: Document object to store
            enriched_doc_metadata: Optional enriched metadata

        Returns:
            Document ID
        """
        try:
            return await vector_module.add_document(
                db_context=self._db,
                doc=doc,
                enriched_doc_metadata=enriched_doc_metadata,
            )
        except Exception as e:
            self._logger.error(f"Failed to add document: {e}")
            raise

    async def get_document_by_id(self, document_id: int) -> "DocumentRecord | None":
        """
        Get a document by its ID.

        Args:
            document_id: The document ID

        Returns:
            Document data or None if not found
        """
        try:
            return await vector_module.get_document_by_id(
                db_context=self._db,
                document_id=document_id,
            )
        except Exception as e:
            self._logger.error(f"Failed to get document by ID {document_id}: {e}")
            raise

    async def delete_document_embeddings(self, document_id: int) -> None:
        """
        Delete all embeddings for a specific document.
        """
        try:
            await vector_module.delete_document_embeddings(
                db_context=self._db, document_id=document_id
            )
        except Exception as e:
            self._logger.error(
                f"Failed to delete embeddings for document {document_id}: {e}"
            )
            raise

    async def add_embedding(
        self,
        document_id: int,
        chunk_index: int,
        embedding_type: str,
        embedding: list[float] | None,
        embedding_model: str,
        content: str | None = None,
        content_hash: str | None = None,
        # ast-grep-ignore: no-dict-any - embedding metadata has varying fields per document type
        embedding_doc_metadata: dict[str, Any] | None = None,
    ) -> None:
        """
        Add an embedding for a document.

        Args:
            document_id: The document ID
            chunk_index: Index of the chunk within the document
            embedding_type: Type of embedding
            embedding: The embedding vector (or None for storage-only)
            embedding_model: Model used to generate embedding
            content: Text content for the embedding
            content_hash: Hash of the content
            embedding_doc_metadata: Optional metadata
        """
        try:
            await vector_module.add_embedding(
                db_context=self._db,
                document_id=document_id,
                chunk_index=chunk_index,
                embedding_type=embedding_type,
                embedding=embedding,
                embedding_model=embedding_model,
                content=content,
                content_hash=content_hash,
                embedding_doc_metadata=embedding_doc_metadata,
            )
        except Exception as e:
            self._logger.error(f"Failed to add embedding: {e}")
            raise
