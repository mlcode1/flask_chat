"""
Agent 工作流服务
支持多步骤推理、工具链调用、复杂任务分解
"""
import json
import logging
from typing import List, Dict, Any, Optional
from dataclasses import dataclass
from app.services.ai_service import AIService
from app.services.tool_service import (
    execute_tool,
    is_dangerous_tool,
    get_dangerous_tool_reason,
)

logger = logging.getLogger(__name__)


@dataclass
class AgentStep:
    """Agent 执行步骤"""
    step_type: str  # 'thinking', 'tool_call', 'response'
    content: str
    tool_name: Optional[str] = None
    tool_args: Optional[Dict] = None
    tool_result: Optional[str] = None


@dataclass
class AgentResult:
    """Agent 执行结果"""
    success: bool
    final_answer: str
    steps: List[AgentStep]
    error: Optional[str] = None


class AgentWorkflow:
    """Agent 工作流引擎"""
    
    def __init__(self, model: str = None, max_steps: int = 5):
        """
        初始化 Agent
        
        Args:
            model: 使用的 LLM 模型
            max_steps: 最大执行步骤数
        """
        self.ai_service = AIService(model=model)
        self.max_steps = max_steps
    
    def run(self, task: str, context: str = "", on_step=None, user_id=None) -> AgentResult:
        """
        执行 Agent 任务
        
        Args:
            task: 用户任务描述
            context: 上下文信息
            on_step: 步骤回调函数，接收 AgentStep 对象
            user_id: 发起请求的用户 ID。必须透传给 execute_tool ——
                     工具内部靠它做仓库权限校验与路径白名单，
                     传 None 等于以匿名身份执行，会绕过归属校验。
            
        Returns:
            AgentResult: 执行结果
        """
        steps = []
        conversation_history = []  # 存储完整对话历史
        
        system_prompt = """你是一个智能助手，能够使用工具解决复杂问题。

你的工作流程：
1. 分析用户任务，制定解决计划
2. 逐步执行计划，必要时调用工具获取信息
3. 综合所有信息，给出最终答案

可用工具：
- get_current_time: 获取当前时间
- knowledge_search: 搜索知识库
- search_code: 搜索代码库（可传 repo 指定仓库）
- read_file: 读取文件内容
- read_code_file: 读取已索引代码库中的文件
- list_dir: 列出目录内容

注意：
- calculate 不是可用工具，算术请直接在 thinking 中完成。
- execute_code / query_database / write_file / edit_file / run_shell / web_search
  属于危险工具，本工作流没有人工确认通道，一律不可调用。
  若任务必须用到它们，请直接给出 final_answer 说明需要用户在对话窗口中操作，
  不要反复尝试调用（会被拒绝并浪费步数）。

输出格式：
每次回复使用以下 JSON 格式：
{
  "thinking": "你的思考过程",
  "action": "next_step" | "use_tool" | "final_answer",
  "tool_name": "工具名称（仅当 action=use_tool 时）",
  "tool_args": {工具参数},
  "final_answer": "最终答案（仅当 action=final_answer 时）"
}

重要规则：
- 如果信息充足，直接给出 final_answer
- 如果需要更多信息，使用合适的工具
- 每个步骤都要有清晰的思考说明
"""
        
        # 初始用户提示
        initial_prompt = f"任务：{task}"
        if context:
            initial_prompt += f"\n\n上下文：{context}"
        
        conversation_history.append({"role": "user", "content": initial_prompt})
        
        for step_num in range(self.max_steps):
            logger.info(f"Agent step {step_num + 1}/{self.max_steps}")
            
            # 构建包含完整历史的提示
            current_prompt = self._build_prompt_with_history(conversation_history)
            
            # 调用 LLM
            response = self.ai_service.sync_complete(current_prompt, system_prompt=system_prompt)
            
            try:
                # 解析响应
                response_json = json.loads(response)
                thinking = response_json.get("thinking", "")
                action = response_json.get("action", "final_answer")
                
                # 记录思考步骤并触发回调
                step = AgentStep(
                    step_type="thinking",
                    content=thinking
                )
                steps.append(step)
                if on_step:
                    on_step(step)
                
                # 处理不同动作
                if action == "final_answer":
                    final_answer = response_json.get("final_answer", "")
                    step = AgentStep(
                        step_type="response",
                        content=final_answer
                    )
                    steps.append(step)
                    if on_step:
                        on_step(step)
                    return AgentResult(
                        success=True,
                        final_answer=final_answer,
                        steps=steps
                    )
                
                elif action == "use_tool":
                    tool_name = response_json.get("tool_name")
                    tool_args = response_json.get("tool_args", {})
                    
                    step = AgentStep(
                        step_type="tool_call",
                        content=f"调用工具: {tool_name}",
                        tool_name=tool_name,
                        tool_args=tool_args
                    )
                    steps.append(step)
                    if on_step:
                        on_step(step)
                    
                    # 危险工具在本路径一律拒绝（fail-closed）。
                    # 确认机制实现在 ai_service.stream_response 里，依赖
                    # conversation_id 与 on_confirm_request 回调；本工作流走
                    # sync_complete，两者都没有，无法弹出确认。
                    # 若放行，LLM 规划的 execute_code / query_database / write_file
                    # 会在无人确认的情况下直接执行。
                    if is_dangerous_tool(tool_name):
                        tool_result = json.dumps({
                            "error": f"Agent 工作流不支持执行危险工具 '{tool_name}'："
                                     f"{get_dangerous_tool_reason(tool_name)}。"
                                     f"请在对话窗口中使用该功能以便人工确认。"
                        }, ensure_ascii=False)
                        logger.warning(
                            f"拒绝 Agent 路径的危险工具调用: {tool_name} (user_id={user_id})"
                        )
                    else:
                        # 执行工具（透传 user_id 以启用归属校验）
                        tool_result = execute_tool(tool_name, tool_args, user_id=user_id)
                    
                    steps[-1].tool_result = tool_result
                    # 再次触发回调以更新工具结果
                    if on_step:
                        on_step(steps[-1])
                    
                    # 将助手响应和工具结果加入历史
                    conversation_history.append({
                        "role": "assistant",
                        "content": response
                    })
                    conversation_history.append({
                        "role": "user",
                        "content": f"工具 {tool_name} 返回结果：\n{tool_result}\n\n请继续执行下一步。"
                    })
                
                else:
                    # 未知动作，继续下一步
                    conversation_history.append({
                        "role": "assistant",
                        "content": response
                    })
                    
            except json.JSONDecodeError:
                logger.warning(f"Failed to parse agent response: {response}")
                steps.append(AgentStep(
                    step_type="response",
                    content=response
                ))
                return AgentResult(
                    success=True,
                    final_answer=response,
                    steps=steps
                )
            except Exception as e:
                logger.error(f"Agent step error: {e}")
                return AgentResult(
                    success=False,
                    final_answer="",
                    steps=steps,
                    error=str(e)
                )
        
        # 超过最大步骤数
        return AgentResult(
            success=False,
            final_answer="任务过于复杂，超过最大执行步骤",
            steps=steps,
            error="Max steps exceeded"
        )
    
    def _build_prompt_with_history(self, history: list) -> str:
        """
        将对话历史构建为单个提示字符串
        
        Args:
            history: 对话历史列表，每项包含 role 和 content
            
        Returns:
            str: 格式化后的提示字符串
        """
        parts = []
        for msg in history:
            role = msg["role"].capitalize()
            content = msg["content"]
            parts.append(f"{role}: {content}")
        
        return "\n\n".join(parts)


class TaskPlanner:
    """任务规划器：将复杂任务分解为子任务"""
    
    def __init__(self, model: str = None):
        self.ai_service = AIService(model=model)
    
    def plan(self, task: str) -> List[str]:
        """
        生成任务计划
        
        Args:
            task: 复杂任务描述
            
        Returns:
            List[str]: 子任务列表
        """
        prompt = f"""将以下任务分解为 3-5 个具体的子任务：

任务：{task}

要求：
1. 每个子任务应该是具体、可执行的
2. 子任务之间应有逻辑顺序
3. 每个子任务用一句话描述

输出格式：
1. 子任务1
2. 子任务2
3. 子任务3
"""
        
        response = self.ai_service.sync_complete([
            {"role": "user", "content": prompt}
        ])
        
        # 解析子任务列表
        lines = response.strip().split('\n')
        subtasks = []
        for line in lines:
            line = line.strip()
            if line and (line[0].isdigit() or line.startswith('-')):
                # 移除序号和符号
                task_text = line.split('.', 1)[-1].strip()
                task_text = task_text.split('-', 1)[-1].strip()
                if task_text:
                    subtasks.append(task_text)
        
        return subtasks
