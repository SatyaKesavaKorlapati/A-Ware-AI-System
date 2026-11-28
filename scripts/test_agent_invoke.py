import sys
from pathlib import Path
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.engine import WarehouseAI
from langchain_core.messages import HumanMessage
import traceback

engine = WarehouseAI()
state = {
    'messages': [HumanMessage(content='Describe this warehouse scene.')],
    'uploaded_images': [],
    'annotated_images': [],
    'mode': 'hybrid',
    'auto_agent': True,
    'tool_results': {}
}
try:
    out = engine.invoke(state)
    print('OK', type(out))
    print('messages len', len(out.get('messages', [])))
except Exception as e:
    traceback.print_exc()
    print('ERROR', e)
