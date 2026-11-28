"""
Deterministic workflow for warehouse queries.

Modes:
- Vision: YOLO detection only
- Database: RAG retrieval only
- Hybrid: YOLO + RAG
- General Chat: LLM only (no tools)

This preserves the current behavior when Auto Agent is OFF.
"""

from __future__ import annotations

import base64
import json
from io import BytesIO
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, StateGraph

from app.state import WarehouseState


def _message_text(message: BaseMessage) -> str:
    """Extract text content from a LangChain message."""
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


def create_deterministic_workflow(llm, extract_vision_tool, query_rag_tool, annotate_tool, analyze_image_with_llm_tool):
    """
    Create deterministic workflow graph.
    
    Args:
        llm: ChatGoogleGenerativeAI instance
        extract_vision_tool: YOLO detection tool
        query_rag_tool: RAG retrieval tool
        annotate_tool: Image annotation tool
    
    Returns:
        Compiled StateGraph
    """
    
    def router_node(state: WarehouseState) -> WarehouseState:
        """Route based on selected mode."""
        mode = state.get("mode", "general")
        uploaded_images = state.get("uploaded_images", [])
        
        next_step = "end"
        
        if mode == "vision" and uploaded_images:
            next_step = "vision"
        elif mode == "database":
            next_step = "rag"
        elif mode == "hybrid" and uploaded_images:
            next_step = "vision"
        elif mode == "general":
            next_step = "synthesis"
        else:
            next_step = "synthesis"
        
        return {
            **state,
            "tool_results": {"next_step": next_step},
        }
    
    def vision_node(state: WarehouseState) -> WarehouseState:
        """Run YOLO detection on uploaded images."""
        from PIL import Image
        
        messages = state.get("messages", [])
        uploaded_images = state.get("uploaded_images", [])
        mode = state.get("mode", "vision")
        
        all_detections: list[dict[str, Any]] = []
        annotated_images: list[bytes] = []
        llm_fallbacks: list[dict[str, Any]] = []
        
        for img_index, image in enumerate(uploaded_images):
            pil_image = image if isinstance(image, Image.Image) else Image.open(image).convert("RGB")
            
            # Encode to base64
            buf = BytesIO()
            pil_image.save(buf, format="PNG")
            image_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
            
            # Run YOLO detection
            detections_json = extract_vision_tool.invoke({"image_base64": image_b64, "conf": 0.25})
            detections = json.loads(detections_json)

            if not detections:
                fallback_text = analyze_image_with_llm_tool.invoke({
                    "image_base64": image_b64,
                    "question": (
                        "YOLO did not detect any warehouse objects. Describe what is visible in the image, "
                        "identify likely warehouse-relevant items, and answer the user's question if possible: "
                        f"{_latest_human_text(messages)}"
                    ),
                })
                llm_fallbacks.append({
                    "image_index": img_index,
                    "analysis": fallback_text,
                })
                annotated_images.append(base64.b64decode(image_b64))
                continue
            
            for detection in detections:
                detection["image_index"] = img_index
            all_detections.extend(detections)
            
            # Annotate image
            annotated_b64 = annotate_tool.invoke({
                "image_base64": image_b64,
                "detections_json": detections_json,
            })
            annotated_bytes = base64.b64decode(annotated_b64)
            annotated_images.append(annotated_bytes)
        
        # Hybrid only continues to RAG if YOLO found something; otherwise the LLM fallback answers directly.
        next_step = "rag" if mode == "hybrid" and all_detections else "synthesis"
        
        return {
            **state,
            "tool_results": {
                "detections": all_detections,
                "annotated_images": annotated_images,
                "vision_fallbacks": llm_fallbacks,
            },
            "annotated_images": annotated_images,
        }
    
    def rag_node(state: WarehouseState) -> WarehouseState:
        """Query warehouse metadata."""
        messages = state.get("messages", [])
        query = _latest_human_text(messages)
        
        rag_docs = query_rag_tool.invoke({"query": query, "top_k": 5})
        
        return {
            **state,
            "tool_results": {
                **(state.get("tool_results") or {}),
                "rag_docs": rag_docs,
            },
        }
    
    def synthesis_node(state: WarehouseState) -> WarehouseState:
        """Generate response using LLM."""
        if llm is None:
            fallback_response = (
                "<thinking>LLM is not configured. Running in fallback mode.</thinking>\n"
                "I can process warehouse queries, but the synthesis model is not available. "
                "Please set GEMINI_API_KEY to enable full responses."
            )
            return {
                **state,
                "messages": [*state.get("messages", []), AIMessage(content=fallback_response)],
            }
        
        messages = state.get("messages", [])
        tool_results = state.get("tool_results", {})
        query = _latest_human_text(messages)
        
        # Build context from tool results
        detections = tool_results.get("detections", [])
        rag_docs = tool_results.get("rag_docs", "")
        vision_fallbacks = tool_results.get("vision_fallbacks", [])
        
        detections_str = (
            f"Detected objects:\n{json.dumps(detections, indent=2)}"
            if detections
            else "No objects detected."
        )
        
        rag_str = rag_docs if rag_docs else "No warehouse metadata retrieved."
        fallback_str = "\n".join(
            f"Image {item.get('image_index', 0) + 1}: {item.get('analysis', '')}"
            for item in vision_fallbacks
        )
        fallback_str = fallback_str or "No LLM image fallback was needed."
        
        prompt = (
            f"User Query: {query}\n\n"
            f"Vision Analysis:\n{detections_str}\n\n"
            f"LLM Image Fallbacks:\n{fallback_str}\n\n"
            f"Warehouse Metadata:\n{rag_str}\n\n"
            "Provide a helpful, natural response based on the available information."
        )
        
        response = llm.invoke([
            SystemMessage(content="You are A-Ware, a helpful warehouse logistics AI. Be concise and friendly."),
            HumanMessage(content=prompt),
        ])
        
        response_text = _message_text(response) if isinstance(response, BaseMessage) else str(response)
        
        return {
            **state,
            "messages": [*messages, AIMessage(content=response_text)],
        }
    
    # Build graph
    builder = StateGraph(WarehouseState)
    builder.add_node("router", router_node)
    builder.add_node("vision", vision_node)
    builder.add_node("rag", rag_node)
    builder.add_node("synthesis", synthesis_node)
    
    builder.set_entry_point("router")
    
    # Conditional routing from router
    builder.add_conditional_edges(
        "router",
        lambda state: state.get("tool_results", {}).get("next_step", "synthesis"),
        {
            "vision": "vision",
            "rag": "rag",
            "synthesis": "synthesis",
            "end": END,
        },
    )
    
    # Vision -> next step
    builder.add_conditional_edges(
        "vision",
        lambda state: state.get("tool_results", {}).get("next_step", "synthesis"),
        {
            "rag": "rag",
            "synthesis": "synthesis",
        },
    )
    
    # RAG -> synthesis
    builder.add_edge("rag", "synthesis")
    
    # Synthesis -> end
    builder.add_edge("synthesis", END)
    
    return builder.compile()
