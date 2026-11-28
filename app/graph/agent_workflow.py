from langgraph.prebuilt import create_react_agent

def create_agent_workflow(llm, tools):
    """
    Create a ReAct agent using LangGraph.
    """
    return create_react_agent(llm, tools)

class AgentWrapper:
    def __init__(self, agent, llm):
        self.agent = agent
        self.llm = llm

    def invoke(self, state: dict) -> dict:
        messages = state.get("messages", [])
        config = {"configurable": {"uploaded_images": state.get("uploaded_images", [])}}
        result = self.agent.invoke({"messages": messages}, config)
        return {**state, "messages": result.get("messages", messages)}

    def stream(self, state: dict):
        messages = state.get("messages", [])
        config = {"configurable": {"uploaded_images": state.get("uploaded_images", [])}}
        for step in self.agent.stream({"messages": messages}, config):
            yield step

def wrap_agent_as_graph(agent, llm):
    """
    Wrap the ReAct agent so it can be invoked with the WarehouseState.
    """
    return AgentWrapper(agent, llm)
