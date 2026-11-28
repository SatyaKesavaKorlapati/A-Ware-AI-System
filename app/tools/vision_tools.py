"""
Vision tools for warehouse image analysis.

Includes:
- YOLO object detection
- Bounding box annotation
"""

from __future__ import annotations

import base64
import json
from io import BytesIO
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from PIL import Image, ImageDraw
from langchain_core.tools import tool


def _base64_to_data_url(image_base64: str, mime_type: str = "image/png") -> str:
    return f"data:{mime_type};base64,{image_base64}"


def _extract_detections_from_yolo(detector, pil_image: Image.Image, conf: float, yolo_to_metadata_cat: dict) -> list[dict[str, Any]]:
    """
    Run YOLO inference on image and return structured detections.
    
    Args:
        detector: YOLO model instance
        pil_image: PIL Image (RGB)
        conf: Confidence threshold
        yolo_to_metadata_cat: Mapping from YOLO labels to metadata categories
    
    Returns:
        List of detection dicts with label, confidence, bbox
    """
    if detector is None:
        return []
    
    result = detector.predict(source=pil_image, conf=conf, verbose=False)[0]
    detections = []
    
    if result.boxes is not None:
        for box in result.boxes:
            label = str(result.names[int(box.cls[0].item())])
            x1, y1, x2, y2 = [int(v) for v in box.xyxy[0].tolist()]
            
            mapped_cat = yolo_to_metadata_cat.get(label, label)
            
            detections.append({
                "label": label,
                "metadata_category": mapped_cat,
                "confidence": float(box.conf[0].item()),
                "bbox": [x1, y1, x2, y2]
            })
    
    return detections


def _draw_boxes_on_image(
    image: Image.Image,
    detections: list[dict[str, Any]],
    display_label_func,
    color_func,
) -> Image.Image:
    """
    Draw bounding boxes on image.
    
    Args:
        image: PIL Image
        detections: List of detection dicts
        display_label_func: Function to convert label to display name
        color_func: Function to get color for label
    
    Returns:
        PIL Image with drawn boxes
    """
    canvas = image.copy()
    draw = ImageDraw.Draw(canvas)
    
    for detection in detections:
        x1, y1, x2, y2 = detection["bbox"]
        color = color_func(detection["label"])
        label_text = f"{display_label_func(detection['label'])} {detection['confidence']:.2f}"
        
        draw.rounded_rectangle((x1, y1, x2, y2), outline=color, width=4, radius=10)
        draw.text((x1 + 5, y1 - 20), label_text, fill=color)
    
    return canvas


def create_extract_image_detections_tool(detector, yolo_to_metadata_cat: dict):
    """
    Factory function to create extract_image_detections tool with captured detector.
    
    Args:
        detector: YOLO model instance or factory function
        yolo_to_metadata_cat: Mapping from YOLO labels to metadata categories
    
    Returns:
        Callable tool that takes base64 image and returns detections
    """
    
    @tool("extract_image_detections")
    def extract_image_detections(config: RunnableConfig, conf: float = 0.25, image_index: int = 0, image_base64: str = None) -> str:
        """
        Detect warehouse objects in image using YOLO.
        
        Args:
            image_base64: Base64-encoded PNG image
            conf: Detection confidence threshold (0.0-1.0)
        
        Returns:
            JSON string of detections with labels, confidence, bounding boxes
        """
        
        # Decode base64 to PIL Image
        if image_base64 is None:
            uploaded_images = config.get("configurable", {}).get("uploaded_images", [])
            if uploaded_images and len(uploaded_images) > image_index:
                pil_image = uploaded_images[image_index]
                if not isinstance(pil_image, Image.Image):
                    pil_image = Image.open(pil_image).convert("RGB")
            else:
                return json.dumps([{"error": "No image provided or index out of bounds."}])
        else:
            raw_bytes = base64.b64decode(image_base64)
            pil_image = Image.open(BytesIO(raw_bytes)).convert("RGB")
        
        # Get detector (call if callable factory)
        det = detector() if callable(detector) else detector
        
        # Run YOLO inference
        detections = _extract_detections_from_yolo(det, pil_image, conf, yolo_to_metadata_cat)
        
        return json.dumps(detections)
    
    return extract_image_detections


def create_annotate_image_tool(display_label_func, color_func):
    """
    Factory function to create annotate_image tool.
    
    Args:
        display_label_func: Function to convert label to display name
        color_func: Function to get color for label
    
    Returns:
        Callable tool that takes image and detections, returns annotated image
    """
    
    @tool("annotate_image")
    def annotate_image(config: RunnableConfig, detections_json: str, image_index: int = 0, image_base64: str = None) -> str:
        """
        Draw bounding boxes on image for detected objects.
        
        Args:
            image_base64: Base64-encoded PNG image
            detections_json: JSON string of detections (with bbox arrays)
        
        Returns:
            Base64-encoded PNG image with boxes drawn
        """
        
        # Decode inputs
        if image_base64 is None:
            uploaded_images = config.get("configurable", {}).get("uploaded_images", [])
            if uploaded_images and len(uploaded_images) > image_index:
                pil_image = uploaded_images[image_index]
                if not isinstance(pil_image, Image.Image):
                    pil_image = Image.open(pil_image).convert("RGB")
            else:
                return "Error: No image provided."
        else:
            raw_bytes = base64.b64decode(image_base64)
            pil_image = Image.open(BytesIO(raw_bytes)).convert("RGB")
        detections = json.loads(detections_json)
        
        # Draw boxes
        annotated = _draw_boxes_on_image(pil_image, detections, display_label_func, color_func)
        
        # Encode output
        buf = BytesIO()
        annotated.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("utf-8")
    
    return annotate_image


def create_analyze_image_with_llm_tool(llm):
    """
    Factory function to create a multimodal fallback vision tool.

    Args:
        llm: ChatGoogleGenerativeAI instance

    Returns:
        Tool that analyzes an image with the LLM when YOLO finds nothing
    """

    @tool("analyze_image_with_llm")
    def analyze_image_with_llm(config: RunnableConfig, question: str = "Describe what is in this image.", image_index: int = 0, image_base64: str = None) -> str:
        """
        Use the LLM's image understanding when YOLO detection returns nothing.

        Args:
            image_base64: Base64-encoded PNG image
            question: User question to answer from the image

        Returns:
            Natural-language analysis of the image
        """
        if llm is None:
            return "LLM image analysis is unavailable because no Gemini model is configured."

        if image_base64 is None:
            uploaded_images = config.get("configurable", {}).get("uploaded_images", [])
            if uploaded_images and len(uploaded_images) > image_index:
                pil_image = uploaded_images[image_index]
                if not isinstance(pil_image, Image.Image):
                    pil_image = Image.open(pil_image).convert("RGB")
                buf = BytesIO()
                pil_image.save(buf, format="PNG")
                img_b64 = base64.b64encode(buf.getvalue()).decode("utf-8")
                data_url = _base64_to_data_url(img_b64)
            else:
                return "Error: No image provided."
        else:
            data_url = _base64_to_data_url(image_base64)

        response = llm.invoke([
            SystemMessage(content="You are A-Ware, a warehouse vision assistant. Describe the image clearly and answer the user's question."),
            HumanMessage(content=[
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": data_url}},
            ]),
        ])

        if hasattr(response, "text") and response.text:
            return response.text
        if hasattr(response, "content"):
            return str(response.content)
        return str(response)

    return analyze_image_with_llm
