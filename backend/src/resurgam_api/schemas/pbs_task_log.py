from pydantic import BaseModel, Field


class TaskLogLineOut(BaseModel):
    n: int = Field(description="Line number in the full log, starting at 1.")
    text: str = Field(description="Text of the log line.")


class TaskLogOut(BaseModel):
    lines: list[TaskLogLineOut] = Field(description="The last up to 5000 lines of the task log, oldest first.")
    truncated: bool = Field(description="True when the log has more lines than returned (the start is cut off).")
