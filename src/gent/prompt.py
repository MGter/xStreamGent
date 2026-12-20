"""系统提示词。M0 只做单轮问答，后续里程碑再扩展。"""

# 作为 messages 中第一条（role=system）发送，用来约定模型的身份和回答风格。
# 相邻的字符串字面量在 Python 里会自动拼接成一个字符串。
SYSTEM_PROMPT = (
    "You are gent, a helpful command-line assistant. "  # 告诉模型它的身份
    "Answer in the language the user uses. "  # 用用户的语言回答
    "Be concise and accurate."  # 简洁、准确
)
