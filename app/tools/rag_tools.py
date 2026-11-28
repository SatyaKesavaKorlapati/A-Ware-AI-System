"""
RAG (Retrieval-Augmented Generation) tools for warehouse metadata.

Includes:
- Spatial metadata retrieval
- ChromaDB via LangChain Chroma wrapper
"""

from __future__ import annotations

from langchain_core.tools import tool


def create_query_spatial_rag_tool(retriever):
    """
    Factory function to create query_spatial_rag tool with captured retriever.
    
    Args:
        retriever: LangChain Retriever instance (e.g., from Chroma.as_retriever())
    
    Returns:
        Callable tool that takes query string and returns matching documents
    """
    
    @tool("query_spatial_rag")
    def query_spatial_rag(query: str, top_k: int = 5) -> str:
        """
        Query warehouse metadata and spatial information.
        
        Retrieves facts about:
        - Rack locations and inventory
        - Aisle organization
        - Shelf levels
        - Object categories and counts
        
        Args:
            query: Natural language query about warehouse inventory or layout
            top_k: Number of results to retrieve (default 5)
        
        Returns:
            Concatenated text of matching warehouse metadata documents
        """
        # Invoke retriever with search kwargs
        docs = retriever.invoke(query)
        
        # Extract page content and concatenate
        if not docs:
            return "No matching warehouse information found."
        
        content = "\n".join([doc.page_content for doc in docs[:top_k]])
        return content
    
    return query_spatial_rag
