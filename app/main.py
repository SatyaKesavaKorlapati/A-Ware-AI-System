import sys
import os
import io
import re
from pathlib import Path

# --- 1. Fix OS File Watcher Error ---
os.environ["STREAMLIT_SERVER_FILE_WATCHER_TYPE"] = "none"

import streamlit as st
from PIL import Image
from langchain_core.messages import AIMessage, HumanMessage

# Add project root to path for relative imports
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.engine import WarehouseAI

# --- 2. Page Configuration ---
st.set_page_config(
    page_title="A-Ware",
    page_icon="✨",
    layout="centered",
    initial_sidebar_state="expanded" 
)

# --- 3. UI CSS Injection ---
st.markdown("""
<style>
    /* Absolute Dark Mode */
    .stApp, [data-testid="stAppViewContainer"] {
        background-color: #0d0d0e !important;
        color: #e3e3e3 !important;
        font-family: 'Inter', 'Roboto', sans-serif;
    }
    
    .main .block-container { background-color: #0d0d0e !important; }
    [data-testid="stBottom"], [data-testid="stBottomBlock"] { background-color: #0d0d0e !important; }
    
    /* FIX: Hide branding but KEEP the sidebar toggle visible */
    #MainMenu { visibility: hidden; }
    footer { visibility: hidden; }
    header { background: transparent !important; }

    /* Sidebar Dark */
    [data-testid="stSidebar"] {
        background-color: #0d0d0e !important;
        border-right: 1px solid #2a2b2c !important;
    }
    [data-testid="stSidebar"] > div { background-color: #0d0d0e !important; }
    
    /* Custom Title Header */
    .a-ware-title {
        font-size: 2.2rem;
        font-weight: 500;
        padding-top: 10px;
        padding-bottom: 30px;
        color: #e3e3e3 !important;
    }

    /* Chat Input Container */
    .stChatInputContainer {
        background-color: #1a1b1c !important;
        border-radius: 30px !important;
        border: 1px solid #2a2b2c !important;
    }
    .stChatInputContainer textarea {
        background-color: #1a1b1c !important;
        color: #e3e3e3 !important;
        -webkit-text-fill-color: #e3e3e3 !important;
        border: none !important;
    }
    
    /* Assistant Message Block */
    [data-testid="stChatMessage"]:nth-child(even) {
        background-color: transparent !important;
        border: none !important;
        padding: 0px 10px;
        margin-bottom: 24px;
        margin-left: 0 !important;
        width: 100% !important;
    }

    /* Expander Styling for Collapsed Thinking */
    [data-testid="stExpander"] {
        background-color: #1a1b1c !important;
        border: 1px solid #2a2b2c !important;
        border-radius: 12px;
        margin-bottom: 15px;
    }
    [data-testid="stExpander"] p, [data-testid="stExpander"] span {
        color: #a8c7fa !important;
        font-size: 0.9rem;
    }
</style>
""", unsafe_allow_html=True)

# --- 4. Engine & State Initialization ---
@st.cache_resource(show_spinner=False)
def load_engine():
    return WarehouseAI()

engine = load_engine()

if "messages" not in st.session_state:
    st.session_state.messages = []
if "active_images" not in st.session_state:
    st.session_state.active_images = []
if "auto_agent" not in st.session_state:
    st.session_state.auto_agent = False
if "mode" not in st.session_state:
    st.session_state.mode = "general"

# --- 5. Sidebar Controls ---
with st.sidebar:
    st.markdown("## A-Ware Controls")
    
    # Hybrid mode selector
    auto_agent = st.checkbox(
        "🤖 Auto Agent Mode",
        value=st.session_state.auto_agent,
        help="Enable ReAct agent to automatically select tools"
    )
    st.session_state.auto_agent = auto_agent
    
    # Mode selector (disabled when Auto Agent is ON)
    if not auto_agent:
        mode = st.selectbox(
            "📍 Execution Mode",
            ["general", "vision", "database", "hybrid"],
            index=["general", "vision", "database", "hybrid"].index(st.session_state.mode),
            help="Select workflow mode for deterministic execution"
        )
        st.session_state.mode = mode
    else:
        st.info("Mode auto-selected by agent")
        st.session_state.mode = "hybrid"  # Agent uses all tools
    
    if st.button("🗑️ Clear All Chat & Context", use_container_width=True):
        st.session_state.messages = []
        st.session_state.active_images = []
        st.rerun()

    st.markdown("---")
    
    with st.expander("🖼️ Manage Active Images", expanded=True):
        if not st.session_state.active_images:
            st.info("No active images.")
        else:
            for idx, img_bytes in enumerate(st.session_state.active_images):
                col1, col2 = st.columns([3, 1])
                with col1:
                    st.image(img_bytes, caption=f"View {idx+1}", use_container_width=True)
                with col2:
                    if st.button("❌", key=f"del_{idx}"):
                        st.session_state.active_images.pop(idx)
                        st.rerun()
            st.caption(f"Count: {len(st.session_state.active_images)} / 5")

# --- 6. Helper Function to Render Thinking Blocks ---
def render_message_content(content):
    """Extracts <thinking> blocks and renders them inside a collapsed expander."""
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and "text" in part:
                parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        content = "\n".join(parts)
    elif not isinstance(content, str):
        content = str(content)

    # Robust fallback just in case tags are missing or malformed
    if "<thinking>" in content:
        match = re.search(r"<thinking>(.*?)(?:</thinking>|$)", content, flags=re.DOTALL)
        if match:
            thinking_text = match.group(1).strip()
            clean_content = re.sub(r"<thinking>.*?(?:</thinking>|$)", "", content, flags=re.DOTALL).strip()
            
            with st.expander("Thought Process"):
                st.markdown(thinking_text)
            st.markdown(clean_content)
        else:
            st.markdown(content)
    else:
        st.markdown(content)


def _session_messages_to_langchain(messages):
    converted = []
    for message in messages:
        if message["role"] == "user":
            converted.append(HumanMessage(content=message["content"]))
        else:
            converted.append(AIMessage(content=message["content"]))
    return converted

# --- 7. Main Chat Interface ---
st.markdown('<div class="a-ware-title">A-Ware</div>', unsafe_allow_html=True)

for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        if msg.get("image_list"):
            cols = st.columns(min(len(msg["image_list"]), 3))
            for i, img_b in enumerate(msg["image_list"]):
                cols[i % 3].image(img_b, use_container_width=True)
        
        render_message_content(msg["content"])
        
        if msg.get("reasoning_steps"):
            with st.expander("Thought Process"):
                for step_text in msg["reasoning_steps"]:
                    st.write(step_text)
                    
        
        if msg.get("annotated_list"):
            st.markdown("### Vision Annotations")
            for i, ann_img in enumerate(msg["annotated_list"]):
                st.image(ann_img, caption=f"View {i+1} Detection", use_container_width=True)

# --- 8. Input & Processing ---
prompt_data = st.chat_input("Ask about spatial data or multiple viewpoints...", accept_file=True, file_type=['png', 'jpg', 'jpeg', 'webp'])

if prompt_data:
    prompt_text = prompt_data.text.strip() if hasattr(prompt_data, 'text') and prompt_data.text else ""
    uploaded_files = prompt_data.get("files") if hasattr(prompt_data, "get") else getattr(prompt_data, "files", [])
    
    just_uploaded_list = []
    if uploaded_files:
        for file in uploaded_files:
            if len(st.session_state.active_images) < 5:
                img_data = file.getvalue()
                st.session_state.active_images.append(img_data)
                just_uploaded_list.append(img_data)
        
        if not prompt_text:
            prompt_text = "Perform an inventory scan on these views."

    if not prompt_text and not st.session_state.active_images:
        st.stop()

    history = [{"role": m["role"], "content": m["content"]} for m in st.session_state.messages]
    langchain_history = _session_messages_to_langchain(st.session_state.messages)
    uploaded_images = [Image.open(io.BytesIO(img_bytes)).convert("RGB") for img_bytes in st.session_state.active_images]
    
    with st.chat_message("user"):
        if just_uploaded_list:
            cols = st.columns(min(len(just_uploaded_list), 3))
            for i, img_b in enumerate(just_uploaded_list):
                cols[i % 3].image(img_b, use_container_width=True)
        st.markdown(prompt_text)
    
    st.session_state.messages.append({
        "role": "user", 
        "content": prompt_text, 
        "image_list": just_uploaded_list if just_uploaded_list else None
    })

    with st.chat_message("assistant"):
        with st.status("✨ Analyzing Facility...", expanded=True) as status:
            final_state = None
            reasoning_steps = []
            for step in engine.stream(
                {
                    "messages": [*langchain_history, HumanMessage(content=prompt_text)],
                    "uploaded_images": uploaded_images,
                    "annotated_images": [],
                    "mode": st.session_state.mode,
                    "auto_agent": st.session_state.auto_agent,
                    "tool_results": {},
                }
            ):
                if isinstance(step, dict):
                    for node_name, state_update in step.items():
                        step_text = ""
                        if node_name == "agent":
                            msgs = state_update.get("messages", [])
                            if msgs:
                                last_msg = msgs[-1]
                                if hasattr(last_msg, "tool_calls") and last_msg.tool_calls:
                                    for tc in last_msg.tool_calls:
                                        step_text = f"🛠️ Agent called tool: `{tc['name']}`"
                                        st.write(step_text)
                                        reasoning_steps.append(step_text)
                                elif hasattr(last_msg, "content") and last_msg.content:
                                    step_text = "🤔 Agent generated response or thought."
                                    st.write(step_text)
                                    reasoning_steps.append(step_text)
                                else:
                                    step_text = "🤖 Agent is processing..."
                                    st.write(step_text)
                                    reasoning_steps.append(step_text)
                        elif node_name == "tools" or node_name == "action":
                            step_text = "✅ Tool executed successfully."
                            st.write(step_text)
                            reasoning_steps.append(step_text)
                        else:
                            step_text = f"⏳ Executing workflow step: {node_name}"
                            st.write(step_text)
                            reasoning_steps.append(step_text)
                        final_state = state_update
            
            if final_state is None:
                final_state = engine.invoke(
                    {
                        "messages": [*langchain_history, HumanMessage(content=prompt_text)],
                        "uploaded_images": uploaded_images,
                        "annotated_images": [],
                        "mode": st.session_state.mode,
                        "auto_agent": st.session_state.auto_agent,
                        "tool_results": {},
                    }
                )
            status.update(label="Scan Complete", state="complete", expanded=False)

        final_message = final_state["messages"][-1]
        final_response = final_message.content if hasattr(final_message, "content") else str(final_message)
        render_message_content(final_response)
        
        if final_state.get("annotated_images"):
            st.markdown("### Aggregated Detections")
            for i, ann in enumerate(final_state.get("annotated_images", [])):
                st.image(ann, caption=f"Annotated View {i+1}", use_container_width=True)

    st.session_state.messages.append({
        "role": "assistant",
        "content": final_response,
        "reasoning_steps": reasoning_steps,
        "annotated_list": final_state.get("annotated_images") if final_state.get("annotated_images") else None,
        "metadata": {
            "yolo_detections": final_state.get("yolo_detections", []),
            "rag_context": final_state.get("rag_context", ""),
            "next_step": final_state.get("next_step", ""),
        }
    })
    
    st.rerun()