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
from app.tools.vision_tools import create_extract_image_detections_tool, create_annotate_image_tool
from app.tools.rag_tools import create_query_spatial_rag_tool
from app.graph.deterministic_workflow import create_deterministic_workflow
from app.graph.agent_workflow import create_agent_workflow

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

# --- 1. GLOBAL MAPPINGS ---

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

FALLBACK_COLORS = ["#ff595e", "#ff924c", "#ffca3a", "#8ac926", "#52b788", "#1982c4", "#4267ac", "#6a4c93", "#f15bb5", "#00bbf9"]

# --- 2. UTILITY FUNCTIONS ---

def _first_existing_path(paths: list[Path]) -> Path | None:
    for path in paths:
        if path.exists():
            return path
    return None


def _build_embedding_function():
    return embedding_functions.SentenceTransformerEmbeddingFunction(
        model_name="sentence-transformers/all-MiniLM-L6-v2"
    )


def load_metadata() -> list[dict[str, Any]]:
    metadata_path = _first_existing_path(METADATA_CANDIDATES)
    if metadata_path is None:
        checked = ", ".join(str(path) for path in METADATA_CANDIDATES)
        raise FileNotFoundError(f"Metadata file not found. Checked: {checked}")

    with metadata_path.open("r", encoding="utf-8") as file:
        return json.load(file)


def _run_ingestion(client, embedding_model, batch_size: int = 256):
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
            metadatas.append(
                {
                    "prim_path": prim_path,
                    "name": name,
                    "category": category,
                    "x": x,
                    "y": y,
                    "z": z,
                }
            )

        collection.upsert(ids=ids, documents=documents, metadatas=metadatas)
        end_idx = min(start_idx + batch_size, total_items)
        print(f"✅ Indexed items {start_idx} to {end_idx}")

    print(f"🚀 Ingestion complete. Database saved to {DB_DIR}")
    return collection


def ensure_database(populate_if_missing: bool = True):
    """
    Ensure warehouse metadata is loaded in ChromaDB.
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
        print(f"♻️ Rebuilding index because count mismatch was detected: {actual_count} != {expected_count}")
        _run_ingestion(client, embedding_model)

    # Return LangChain Chroma wrapper instead of raw collection
    vectorstore = Chroma(
        client=client,
        collection_name=COLLECTION_NAME,
        embedding_function=embedding_model,
    )
    return vectorstore.as_retriever()


def _display_name(label: str) -> str:
    return DISPLAY_LABELS.get(label, label).replace("_", " ")

def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    color = hex_color.lstrip("#")
    return tuple(int(color[i : i + 2], 16) for i in (0, 2, 4))

def _text_color_for_background(hex_color: str) -> str:
    r, g, b = _hex_to_rgb(hex_color)
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255
    return "#04121b" if luminance > 0.65 else "#ecf6ff"

def _color_for_label(label: str) -> str:
    if label in CLASS_COLORS: return CLASS_COLORS[label]
    digest = hashlib.md5(label.encode("utf-8")).hexdigest()
    return FALLBACK_COLORS[int(digest, 16) % len(FALLBACK_COLORS)]


def _image_to_base64(image: Image.Image) -> str:
    import base64

    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("utf-8")


def _base64_to_image(image_data: str) -> Image.Image:
    import base64

    raw_bytes = base64.b64decode(image_data)
    return Image.open(BytesIO(raw_bytes)).convert("RGB")


def _message_text(message: BaseMessage) -> str:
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
    for message in reversed(messages):
        if getattr(message, "type", "") == "human":
            return _message_text(message)
    return ""


def _history_text(messages: list[BaseMessage]) -> str:
    previous_turns: list[str] = []
    for message in messages[:-1]:
        role = "User" if getattr(message, "type", "") == "human" else "A-Ware"
        previous_turns.append(f"{role}: {_message_text(message)}")
    return "\n".join(previous_turns) if previous_turns else "No previous conversation context."


def _looks_like_spatial_query(query: str) -> bool:
    query_lower = query.lower()
    spatial_terms = [
        "aisle",
        "rack",
        "shelf",
        "level",
        "where",
        "location",
        "distribution",
        "how many",
        "count",
        "inventory",
        "scan",
        "detect",
        "show",
        "spot",
        "highlight",
        "mark",
    ]
    return any(term in query_lower for term in spatial_terms)

# --- 3. WAREHOUSE AI ENGINE ---

class WarehouseAI:
    def __init__(self):
        os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
        
        print("🧠 Initializing A-Ware Cognitive Engine...")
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
        self.gemini_unavailable_reason = None if api_key else "GEMINI_API_KEY missing; using local fallback responses."

        print("📁 Loading Hierarchical Facts...")
        self.collection = ensure_database(populate_if_missing=True)
        self.facts = self._load_verified_summaries()
        
        self.yolo_model_path = self._resolve_yolo_model_path()
        self.detector = None
        self.extract_image_detections = self._build_extract_image_detections_tool()
        self.query_spatial_rag = self._build_query_spatial_rag_tool()
        self.graph = self._build_graph()
        self.app = self.graph
        print("✅ Backend Ready.")

    def _resolve_yolo_model_path(self) -> str | None:
        model_path = _first_existing_path([PRIMARY_YOLO_MODEL, BACKUP_YOLO_MODEL])
        if model_path is None:
            print("⚠️ YOLO model not found in either expected location.")
            return None

        if model_path == PRIMARY_YOLO_MODEL:
            print(f"✅ Using primary YOLO model: {model_path}")
        else:
            print(f"⚠️ Primary YOLO model missing, using backup: {model_path}")
        return str(model_path)

    def _build_extract_image_detections_tool(self):
        @tool("extract_image_detections")
        def extract_image_detections(image_data: str, conf: float = 0.25) -> list[dict[str, Any]]:
            """Run YOLO over an image encoded as base64 and return raw detections."""
            pil_image = _base64_to_image(image_data)
            return self.detect_objects(pil_image, conf=conf)

        return extract_image_detections

    def _build_query_spatial_rag_tool(self):
        @tool("query_spatial_rag")
        def query_spatial_rag(query: str, top_k: int = 5) -> str:
            """Query the warehouse ChromaDB index and return matching spatial context."""
            result = self.collection.query(query_texts=[query], n_results=top_k)
            documents = result.get("documents", [[]])[0]
            return "\n".join(documents)

        return query_spatial_rag

    def _latest_message_text(self, messages: list[BaseMessage]) -> str:
        return _latest_human_text(messages)

    def _classify_next_step(self, query: str, has_images: bool) -> str:
        if has_images and _looks_like_spatial_query(query):
            return "vision_then_rag"
        if has_images:
            return "vision"
        return "rag"

    def intent_router_node(self, state: WarehouseState) -> WarehouseState:
        messages = state.get("messages", [])
        query = self._latest_message_text(messages)
        uploaded_images = state.get("uploaded_images", [])
        next_step = self._classify_next_step(query, bool(uploaded_images))
        return {
            "messages": messages,
            "uploaded_images": uploaded_images,
            "yolo_detections": state.get("yolo_detections", []),
            "rag_context": state.get("rag_context", ""),
            "next_step": next_step,
            "annotated_images": state.get("annotated_images", []),
        }

    def vision_node(self, state: WarehouseState) -> WarehouseState:
        uploaded_images = state.get("uploaded_images", [])
        query = self._latest_message_text(state.get("messages", []))
        all_detections: list[dict[str, Any]] = []
        annotated_images: list[bytes] = []

        for image_index, image in enumerate(uploaded_images):
            pil_image = image if isinstance(image, Image.Image) else Image.open(image).convert("RGB")
            detections = self.extract_image_detections.invoke({
                "image_data": _image_to_base64(pil_image),
                "conf": 0.25,
            })
            if isinstance(detections, str):
                detections = json.loads(detections)
            for detection in detections:
                detection["image_index"] = image_index
            all_detections.extend(detections)
            annotated_images.append(self._image_to_png_bytes(self._draw_boxes(pil_image, detections)))

        next_step = "rag" if state.get("next_step") == "vision_then_rag" else "synthesis"
        return {
            "messages": state.get("messages", []),
            "uploaded_images": uploaded_images,
            "yolo_detections": all_detections,
            "rag_context": state.get("rag_context", ""),
            "next_step": next_step,
            "annotated_images": annotated_images,
        }

    def rag_node(self, state: WarehouseState) -> WarehouseState:
        messages = state.get("messages", [])
        query = self._latest_message_text(messages)
        rag_context = self.query_spatial_rag.invoke({"query": query, "top_k": 5})
        return {
            "messages": messages,
            "uploaded_images": state.get("uploaded_images", []),
            "yolo_detections": state.get("yolo_detections", []),
            "rag_context": rag_context,
            "next_step": "synthesis",
            "annotated_images": state.get("annotated_images", []),
        }

    def synthesis_node(self, state: WarehouseState) -> WarehouseState:
        messages = state.get("messages", [])
        query = self._latest_message_text(messages)
        detection_summary = json.dumps(state.get("yolo_detections", []), indent=2) if state.get("yolo_detections") else "[]"
        rag_context = state.get("rag_context", "") or "No RAG context was needed."
        history = _history_text(messages)

        if self.llm is None:
            fallback_text = (
                "<thinking>LangGraph is running locally, but GEMINI_API_KEY is missing.</thinking>"
                "I can process the app workflow, but the synthesis model is not configured on this machine."
            )
            return {
                "messages": [*messages, AIMessage(content=fallback_text)],
                "uploaded_images": state.get("uploaded_images", []),
                "yolo_detections": state.get("yolo_detections", []),
                "rag_context": rag_context,
                "next_step": "done",
                "annotated_images": state.get("annotated_images", []),
            }

        prompt = (
            "You are A-Ware, a warehouse assistant. Answer naturally and stay grounded in the provided context. "
            "If image detections are available, use them. If the retrieval context is available, use it. "
            "Do not mention internal implementation details unless the user asks.\n\n"
            f"Conversation history:\n{history}\n\n"
            f"Latest user query:\n{query}\n\n"
            f"YOLO detections:\n{detection_summary}\n\n"
            f"Spatial RAG context:\n{rag_context}\n\n"
            "Return a concise answer with optional <thinking> tags if you want to preserve the current UI rendering."
        )
        response = self.llm.invoke([SystemMessage(content="You are A-Ware, a helpful warehouse logistics AI."), HumanMessage(content=prompt)])
        response_text = _message_text(response) if isinstance(response, BaseMessage) else str(response)
        return {
            "messages": [*messages, AIMessage(content=response_text)],
            "uploaded_images": state.get("uploaded_images", []),
            "yolo_detections": state.get("yolo_detections", []),
            "rag_context": rag_context,
            "next_step": "done",
            "annotated_images": state.get("annotated_images", []),
        }

    def _build_graph(self):
        builder = StateGraph(WarehouseState)
        builder.add_node("intent_router_node", self.intent_router_node)
        builder.add_node("vision_node", self.vision_node)
        builder.add_node("rag_node", self.rag_node)
        builder.add_node("synthesis_node", self.synthesis_node)

        builder.set_entry_point("intent_router_node")
        builder.add_conditional_edges(
            "intent_router_node",
            lambda state: state["next_step"],
            {
                "vision": "vision_node",
                "vision_then_rag": "vision_node",
                "rag": "rag_node",
            },
        )
        builder.add_conditional_edges(
            "vision_node",
            lambda state: state["next_step"],
            {
                "rag": "rag_node",
                "synthesis": "synthesis_node",
            },
        )
        builder.add_edge("rag_node", "synthesis_node")
        builder.add_edge("synthesis_node", END)
        return builder.compile()

    def _load_verified_summaries(self) -> dict[str, Any]:
        meta = self.collection.metadata
        return {
            "global": json.loads(meta.get("global_summary", "{}")),
            "aisle": json.loads(meta.get("aisle_summary", "{}")),
            "rack": json.loads(meta.get("rack_summary", "{}")),
            "shelf": json.loads(meta.get("shelf_summary", "{}")),
            "total": meta.get("total_items", 0)
        }

    def _get_detector(self):
        if self.detector is None:
            if not self.yolo_model_path:
                return None
            self.detector = YOLO(self.yolo_model_path)
        return self.detector

    def _get_target_categories(self, current_query: str, history: list[dict[str, str]] | None) -> list[str]:
        """Intelligent spotting logic: Independent by default, cumulative if requested."""
        query_lower = current_query.lower()
        
        # 1. Trigger 'everything' mode
        if re.search(r"\b(all|every|everything)\b", query_lower):
            return []
            
        # 2. Extract targets from current query
        current_targets = set()
        for alias, canonical in CATEGORY_ALIASES.items():
            if re.search(rf"\b{alias}\b", query_lower):
                current_targets.add(canonical)

        # 3. Intent Detection: Check for accumulative keywords ("prev", "previous", "along with")
        accumulative_keywords = [r"along with", r"\bprev", r"\bprevious", r"\bkeep", r"\badd\b", r"\balso\b"]
        is_accumulative = any(re.search(kw, query_lower) for kw in accumulative_keywords)

        if is_accumulative and history:
            # Fetch targets from the LAST user message and add them to current targets
            for msg in reversed(history):
                if msg["role"] == "user":
                    last_query_lower = msg["content"].lower()
                    for alias, canonical in CATEGORY_ALIASES.items():
                        if re.search(rf"\b{alias}\b", last_query_lower):
                            current_targets.add(canonical)
                    break # Only fetch from the immediate previous message

        return list(current_targets)

    def _format_history(self, history: list[dict[str, str]] | None) -> str:
        if not history:
            return "No previous conversation context."
        
        formatted = []
        for msg in history[-4:]:
            role = "User" if msg["role"] == "user" else "A-Ware"
            text = msg.get("content", "")
            formatted.append(f"{role}: {text}")
            
        return "\n".join(formatted)

    def _get_spatial_context(self, query: str, history: list[dict[str, str]] | None) -> str:
        q = query.lower()
        aisle = re.search(r"\baisle\s*(\d+)\b", q)
        rack = re.search(r"\brack\s*(\d+)\b", q)
        shelf = re.search(r"\b(?:shelf|level|layer)\s*(\d+)\b", q)
        cats = self._get_target_categories(query, history)

        ctx = [f"GLOBAL SNAPSHOT: {self.facts['total']} total objects indexed."]
        
        if cats:
            for cat in cats:
                count = self.facts['global'].get(cat, 0)
                ctx.append(f"Fact: {count} {cat}(s) in the warehouse.")
                breakdown = {f"Rack {r}": self.facts['rack'].get(str(r), {}).get(cat, 0) for r in range(1, 13)}
                ctx.append(f"Rack Distribution for '{cat}': {breakdown}")

        elif "racks" in q or "every rack" in q or "all racks" in q or "distribution" in q:
            ctx.append(f"VERIFIED FULL RACK INVENTORY: {self.facts['rack']}")

        if aisle:
            aid = str(aisle.group(1))
            data = self.facts['aisle'].get(aid, {})
            ctx.append(f"AISLE {aid} GROUND TRUTH: Contains {sum(data.values())} total items. Breakdown: {dict(data)}")

        if rack:
            rid = str(rack.group(1))
            data = self.facts['rack'].get(rid, {})
            ctx.append(f"RACK {rid} GROUND TRUTH: Contains {sum(data.values())} total items. Breakdown: {dict(data)}")

        if rack and shelf:
            key = f"rack_{rack.group(1)}_shelf_{shelf.group(1)}"
            data = self.facts['shelf'].get(key, {})
            ctx.append(f"SHELF {shelf.group(1)} of RACK {rack.group(1)} GROUND TRUTH: Contains {dict(data)}")

        return "\n".join(ctx)

    def detect_objects(self, image, conf: float = 0.25):
        pil_image = image.convert("RGB") if isinstance(image, Image.Image) else Image.open(image).convert("RGB")
        detector = self._get_detector()
        if detector is None:
            return []

        result = detector.predict(source=pil_image, conf=conf, verbose=False)[0]
        
        detections = []
        if result.boxes is not None:
            for box in result.boxes:
                label = str(result.names[int(box.cls[0].item())])
                x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
                
                mapped_cat = YOLO_TO_METADATA_CATEGORY.get(label, label)
                
                detections.append({
                    "label": label,
                    "metadata_category": mapped_cat,
                    "confidence": float(box.conf[0].item()),
                    "bbox": [x1, y1, x2, y2]
                })
        return detections

    def process_image_query(self, image, user_query: str, history=None):
        pil_image = image.convert("RGB") if isinstance(image, Image.Image) else Image.open(image).convert("RGB")
        all_detections = self.detect_objects(pil_image)
        
        target_cats = self._get_target_categories(user_query, history)
        if target_cats:
            highlighted_detections = [d for d in all_detections if d["metadata_category"] in target_cats]
        else:
            highlighted_detections = all_detections

        vision_info = ", ".join([f"{_display_name(k)} (x{v})" for k, v in Counter(d["label"] for d in all_detections).items()])
        fact_context = self._get_spatial_context(user_query, history)
        chat_history = self._format_history(history)
        
        res = self.collection.query(query_texts=[user_query], n_results=5)
        rag_docs = "\n".join(res.get("documents", [[]])[0])

        prompt = (
            f"You MUST wrap your internal reasoning inside <thinking>...</thinking> tags at the very beginning of your response.\n"
            f"Write a natural, conversational response. Speak like a warehouse assistant. "
            f"Do NOT say 'According to VERIFIED DATA'. State the numbers clearly but casually.\n\n"
            f"CONVERSATION HISTORY:\n{chat_history}\n\n"
            f"Relevant Context Data:\n{fact_context}\n\n"
            f"Current Vision Detection: {vision_info}\n\n"
            f"Specific Database Records:\n{rag_docs}\n\n"
            f"User Query: {user_query}"
        )

        answer = self._call_gemini(prompt, pil_image)
        canvas = self._draw_boxes(pil_image, highlighted_detections)
        return answer, {"highlighted_cats": target_cats}, self._image_to_png_bytes(canvas)

    def process_text_query(self, user_query: str, history=None):
        fact_context = self._get_spatial_context(user_query, history)
        chat_history = self._format_history(history)
        
        res = self.collection.query(query_texts=[user_query], n_results=15)
        rag_docs = "\n".join(res.get("documents", [[]])[0])

        prompt = (
            f"You MUST wrap your internal reasoning inside <thinking>...</thinking> tags at the very beginning of your response.\n"
            f"Write a natural, conversational response. Do NOT use the phrase 'VERIFIED DATA'.\n\n"
            f"CONVERSATION HISTORY:\n{chat_history}\n\n"
            f"Fact Context:\n{fact_context}\n\n"
            f"Detailed Records:\n{rag_docs}\n\n"
            f"User Query: {user_query}"
        )
        return self._call_gemini(prompt), {"used_fact_layer": True}

    def _draw_boxes(self, img, detections):
        canvas = img.copy()
        draw = ImageDraw.Draw(canvas)
        for d in detections:
            x1, y1, x2, y2 = d["bbox"]
            color = _color_for_label(d["label"])
            label = f"{_display_name(d['label'])} {d['confidence']:.2f}"
            draw.rounded_rectangle((x1, y1, x2, y2), outline=color, width=4, radius=10)
            draw.text((x1+5, y1-20), label, fill=color)
        return canvas

    def _image_to_png_bytes(self, image):
        buf = BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue()

    def _call_gemini(self, prompt, image=None):
        if self.llm is None:
            if image is not None:
                return "<thinking>Gemini is unavailable locally, so the assistant is running in fallback mode.</thinking>Vision analysis is currently limited because the language model is not configured on this machine."
            return "<thinking>Gemini is unavailable locally, so the assistant is running in fallback mode.</thinking>I can load the app, but I need GEMINI_API_KEY to generate full answers."

        response = self.llm.invoke([SystemMessage(content="You are A-Ware, a helpful warehouse logistics AI."), HumanMessage(content=prompt)])
        return _message_text(response) if isinstance(response, BaseMessage) else str(response)

    def process_scene(self, image, user_query: str, history=None):
        return self.process_image_query(image, user_query, history)