"""
A-Ware Hybrid Warehouse Logistics Engine

Simplified orchestrator for deterministic and agent-based workflows.
Loads:
- LLM (ChatGoogleGenerativeAI)
- RAG retriever (LangChain Chroma)
- Tools (vision, RAG, annotation)
- Workflow graphs (deterministic & agent)

Selects appropriate workflow based on auto_agent flag.
"""

from __future__ import annotations

import os
import re
import hashlib
import json
from collections import Counter
from io import BytesIO
from pathlib import Path
from typing import Any

import chromadb
from chromadb.utils import embedding_functions
from PIL import Image, ImageDraw
import torch
from ultralytics import YOLO
from dotenv import load_dotenv
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_chroma import Chroma
from langgraph.graph import END, StateGraph

from app.state import WarehouseState
from app.tools.vision_tools import (
    create_extract_image_detections_tool,
    create_annotate_image_tool,
    create_analyze_image_with_llm_tool,
)
from app.tools.rag_tools import create_query_spatial_rag_tool
from app.graph.deterministic_workflow import create_deterministic_workflow
from app.graph.agent_workflow import create_agent_workflow, wrap_agent_as_graph

# ============================================================================
# CONSTANTS & CONFIGURATION
# ============================================================================

PROJECT_ROOT = Path(__file__).resolve().parents[1]
load_dotenv(PROJECT_ROOT / ".env", override=False)

PRIMARY_YOLO_MODEL = PROJECT_ROOT / "Python" / "Models" / "lar1r.pt"
BACKUP_YOLO_MODEL = PROJECT_ROOT / "Models" / "YOLO" / "lar1r.pt"
METADATA_CANDIDATES = [
    PROJECT_ROOT / "MDta" / "warehouse_rag_metadata_full.json",
    PROJECT_ROOT / "Python" / "Scripts" / "warehouse_rag_metadata_full.json",
    PROJECT_ROOT / "MDta" / "warehouse_rag_metadata_full_old.json",
]
DB_DIR = PROJECT_ROOT / "app" / "database"
COLLECTION_NAME = "warehouse_inventory"

# Category mappings for YOLO detections
CATEGORY_ALIASES = {
    "box": "box", "boxes": "box", "carton": "box", "cartons": "box",
    "crate": "crate", "crates": "crate", "rack": "rack", "racks": "rack",
    "shelf": "rack", "shelves": "rack", "bottle": "bottle", "bottles": "bottle",
    "sign": "sign", "signs": "sign", "fire extinguisher": "extinguisher",
    "extinguisher": "extinguisher", "extinguishers": "extinguisher",
    "forklift": "forklift", "forklifts": "forklift", "barrel": "barrel",
    "barel": "barrel", "barrels": "barrel", "cone": "cone", "cones": "cone",
    "pallet": "pallet", "pallets": "pallet", "fuse box": "fuse_box",
    "fuse_box": "fuse_box", "emergency board": "emergency_board",
    "paper note": "paper_note", "floor decal": "floor_decal",
    "pillar": "pillar", "pillars": "pillar", "bracket": "bracket",
    "brackets": "bracket", "lamp": "lamp", "lamps": "lamp",
    "wire": "wire", "wires": "wire", "cart": "cart", "carts": "cart",
    "bucket": "bucket", "buckets": "bucket", "barcode": "barcode",
    "barcodes": "barcode", "floor": "floor",
}

YOLO_TO_METADATA_CATEGORY = {
    "pillar": "pillar", "bracket": "bracket", "lamp": "lamp",
    "paper_shortcut": "paper_shortcut", "sign": "sign", "wire": "wire",
    "box": "box", "floor_decal": "floor", "paper_note": "paper_shortcut",
    "pallet": "pallet", "crate": "crate", "barel": "barrel", "barrel": "barrel",
    "fuse_box": "fuse_box", "fire_extinguisher": "extinguisher", "forklift": "forklift",
    "bucket": "bucket", "barcode": "barcode", "bottle": "bottle",
    "cart": "cart", "cone": "cone", "emergency_board": "emergency_board",
}

DISPLAY_LABELS = {
    "barel": "barrel", "fire_extinguisher": "fire extinguisher",
    "floor_decal": "floor decal", "paper_note": "paper note",
    "paper_shortcut": "paper shortcut", "fuse_box": "fuse box",
    "emergency_board": "emergency board",
}

CLASS_COLORS = {
    "pillar": "#d64550", "bracket": "#ef7d57", "lamp": "#f4a259",
    "paper_shortcut": "#ffd166", "sign": "#06d6a0", "wire": "#2ec4b6",
    "box": "#118ab2", "floor_decal": "#83c5be", "paper_note": "#ffca3a",
    "pallet": "#8d99ae", "crate": "#3a86ff", "barel": "#e63946",
    "fuse_box": "#9b5de5", "fire_extinguisher": "#f94144",
    "forklift": "#ff6b6b", "bucket": "#43aa8b", "barcode": "#577590",
    "bottle": "#4cc9f0", "cart": "#4361ee", "cone": "#f8961e",
    "emergency_board": "#f72585",
}

FALLBACK_COLORS = [
    "#ff595e", "#ff924c", "#ffca3a", "#8ac926", "#52b788",
    "#1982c4", "#4267ac", "#6a4c93", "#f15bb5", "#00bbf9"
]

# ============================================================================
# UTILITY FUNCTIONS
# ============================================================================

def _first_existing_path(paths: list[Path]) -> Path | None:
    """Return first path that exists, or None."""
    for path in paths:
        if path.exists():
            return path
    return None


class SafeEmbeddingFunction:
    def __init__(self, model_name="all-MiniLM-L6-v2"):
        from sentence_transformers import SentenceTransformer
        self._model = SentenceTransformer(model_name)

    def __call__(self, input: list[str]) -> list[list[float]]:
        # Encode returns a numpy array. We convert to list of lists of floats
        embeddings = self._model.encode(list(input))
        if hasattr(embeddings, "tolist"):
            return embeddings.tolist()
        return [list(map(float, e)) for e in embeddings]

def _build_embedding_function():
    """Create embedding function for Chroma."""
    return SafeEmbeddingFunction(model_name="all-MiniLM-L6-v2")


def load_metadata() -> list[dict[str, Any]]:
    """Load warehouse metadata from JSON file."""
    metadata_path = _first_existing_path(METADATA_CANDIDATES)
    if metadata_path is None:
        checked = ", ".join(str(path) for path in METADATA_CANDIDATES)
        raise FileNotFoundError(f"Metadata file not found. Checked: {checked}")

    with metadata_path.open("r", encoding="utf-8") as file:
        return json.load(file)


def _run_ingestion(client, embedding_model, batch_size: int = 256):
    """Index warehouse metadata into Chroma."""
    data = load_metadata()

    if COLLECTION_NAME in {collection.name for collection in client.list_collections()}:
        client.delete_collection(COLLECTION_NAME)

    collection = client.get_or_create_collection(
        name=COLLECTION_NAME,
        embedding_function=embedding_model,
        metadata={"description": "Spatial warehouse metadata for multimodal RAG"},
    )

    total_items = len(data)
    print(f"📦 Total items to process: {total_items}")

    for start_idx in range(0, total_items, batch_size):
        batch = data[start_idx : start_idx + batch_size]
        ids = []
        documents = []
        metadatas = []

        for offset, entry in enumerate(batch):
            world_position = entry.get("world_position", {})
            prim_path = entry.get("prim_path", f"/unknown/{start_idx + offset}")
            name = entry.get("name", "unknown")
            category = entry.get("category", "unknown")
            x = world_position.get("x", 0.0)
            y = world_position.get("y", 0.0)
            z = world_position.get("z", 0.0)

            ids.append(prim_path)
            documents.append(
                entry.get(
                    "text_context",
                    f"Object {name} belongs to category {category} at coordinates ({x}, {y}, {z}).",
                )
            )
            metadatas.append({
                "prim_path": prim_path,
                "name": name,
                "category": category,
                "x": x,
                "y": y,
                "z": z,
            })

        collection.upsert(ids=ids, documents=documents, metadatas=metadatas)
        end_idx = min(start_idx + batch_size, total_items)
        print(f"✅ Indexed items {start_idx} to {end_idx}")

    print(f"🚀 Ingestion complete. Database saved to {DB_DIR}")
    return collection


def ensure_database(populate_if_missing: bool = True):
    """
    Ensure warehouse metadata is indexed in ChromaDB.
    Returns a LangChain Chroma retriever for RAG queries.
    """
    DB_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(DB_DIR))
    embedding_model = _build_embedding_function()
    expected_count = len(load_metadata())
    existing_names = {collection.name for collection in client.list_collections()}

    if COLLECTION_NAME not in existing_names:
        if not populate_if_missing:
            raise RuntimeError(f"Collection {COLLECTION_NAME} does not exist.")
        _run_ingestion(client, embedding_model)

    collection = client.get_collection(name=COLLECTION_NAME, embedding_function=embedding_model)
    actual_count = collection.count()
    if actual_count != expected_count and populate_if_missing:
        print(f"♻️ Rebuilding index: {actual_count} != {expected_count}")
        _run_ingestion(client, embedding_model)

    # Return LangChain Chroma wrapper as retriever
    vectorstore = Chroma(
        client=client,
        collection_name=COLLECTION_NAME,
        embedding_function=embedding_model,
    )
    return vectorstore.as_retriever()


def _display_name(label: str) -> str:
    """Convert label to display name."""
    return DISPLAY_LABELS.get(label, label).replace("_", " ")


def _color_for_label(label: str) -> str:
    """Get color for a detection label."""
    if label in CLASS_COLORS:
        return CLASS_COLORS[label]
    digest = hashlib.md5(label.encode("utf-8")).hexdigest()
    return FALLBACK_COLORS[int(digest, 16) % len(FALLBACK_COLORS)]


def _message_text(message: BaseMessage) -> str:
    """Extract text from LangChain message."""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text", part)))
            else:
                parts.append(str(part))
        return "\n".join(parts)
    return str(content)


def _latest_human_text(messages: list[BaseMessage]) -> str:
    """Get the latest user message text."""
    for message in reversed(messages):
        if getattr(message, "type", "") == "human":
            return _message_text(message)
    return ""


# ============================================================================
# YOLO DETECTOR FACTORY
# ============================================================================

def _resolve_yolo_model_path() -> str | None:
    """Resolve YOLO model path with fallback."""
    model_path = _first_existing_path([PRIMARY_YOLO_MODEL, BACKUP_YOLO_MODEL])
    if model_path is None:
        print("⚠️ YOLO model not found in either location.")
        return None

    if model_path == PRIMARY_YOLO_MODEL:
        print(f"✅ Using primary YOLO model: {model_path}")
    else:
        print(f"⚠️ Using backup YOLO model: {model_path}")
    return str(model_path)


def _get_detector_factory(model_path: str | None):
    """
    Create a detector factory that lazily loads YOLO model.
    Returns a callable that gets/creates the detector on first call.
    """
    detector_cache = [None]

    def get_detector():
        if detector_cache[0] is None:
            if not model_path:
                return None
            detector_cache[0] = YOLO(model_path)
        return detector_cache[0]

    return get_detector


# ============================================================================
# WAREHOUSE AI ENGINE
# ============================================================================

class WarehouseAI:
    """
    Hybrid warehouse logistics engine supporting both deterministic and agent modes.

    Loads:
    - LLM (Gemini 3.5 Flash via LangChain)
    - RAG retriever (ChromaDB with semantic search)
    - Tools (YOLO detection, RAG queries, image annotation)
    - Workflow graphs (deterministic mode-based routing, agent ReAct)

    Invokes appropriate graph based on auto_agent flag in state.
    """

    def __init__(self):
        """Initialize engine with LLM, retriever, tools, and graphs."""
        os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

        print("🧠 Initializing A-Ware Hybrid Cognitive Engine...")

        # Initialize LLM
        api_key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        self.model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
        self.llm = (
            ChatGoogleGenerativeAI(
                model=self.model_name,
                google_api_key=api_key,
                temperature=0.1,
            )
            if api_key
            else None
        )

        if not api_key:
            print("⚠️ GEMINI_API_KEY missing; using local fallback mode.")

        # Initialize RAG retriever (avoid eager population/downloads)
        print("📁 Loading Warehouse Metadata (deferred)...")
        try:
            # Do not populate/index on init to avoid remote model downloads
            self.retriever = ensure_database(populate_if_missing=False)
        except Exception as e:
            print(f"⚠️ RAG retriever unavailable: {e}")
            self.retriever = None

        # Setup YOLO detector factory
        yolo_model_path = _resolve_yolo_model_path()
        detector_factory = _get_detector_factory(yolo_model_path)

        # Create tools using factories
        self.extract_image_detections = create_extract_image_detections_tool(
            detector_factory,
            YOLO_TO_METADATA_CATEGORY,
        )

        self.annotate_image = create_annotate_image_tool(
            _display_name,
            _color_for_label,
        )

        self.analyze_image_with_llm = create_analyze_image_with_llm_tool(self.llm)

        # Create RAG tool; provide a safe fallback when retriever is missing
        if self.retriever:
            self.query_spatial_rag = create_query_spatial_rag_tool(self.retriever)
        else:
            @tool("query_spatial_rag")
            def _rag_unavailable(query: str, top_k: int = 5) -> str:
                """Fallback tool when RAG is unavailable. Always returns an error message."""
                return "RAG retriever is unavailable in this environment."

            self.query_spatial_rag = _rag_unavailable

        tools = [self.extract_image_detections, self.query_spatial_rag, self.annotate_image, self.analyze_image_with_llm]

        # Create workflow graphs
        self.deterministic_graph = create_deterministic_workflow(
            self.llm,
            self.extract_image_detections,
            self.query_spatial_rag,
            self.annotate_image,
            self.analyze_image_with_llm,
        )

        self.agent_graph = None
        try:
            agent = create_agent_workflow(self.llm, tools)
            # Wrap agent into a StateGraph-compatible callable
            self.agent_graph = wrap_agent_as_graph(agent, self.llm)
        except Exception as e:
            print(f"⚠️ Agent mode setup failed: {e}")

        self.app = self  # For backwards compatibility with Streamlit
        print("✅ Backend Ready (Hybrid Mode).")

    def invoke(self, state: dict) -> dict:
        """
        Execute appropriate workflow based on auto_agent flag.

        Args:
            state: WarehouseState with messages, images, mode, auto_agent flag

        Returns:
            Updated state with AI response messages
        """
        auto_agent = state.get("auto_agent", False)

        if auto_agent and self.agent_graph:
            # Use ReAct agent mode. Support both callable wrappers and objects.
            if callable(self.agent_graph):
                return self.agent_graph(state)
            if hasattr(self.agent_graph, "invoke"):
                return self.agent_graph.invoke(state)
            raise RuntimeError("Agent graph is in an unexpected format.")
        else:
            # Use deterministic mode (default)
            return self.deterministic_graph.invoke(state)
