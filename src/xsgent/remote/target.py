"""远程目标：``user@host:/path``、``user@host:~/dir``、``ssh://user@host:2222/path``。"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SCP_FORM = re.compile(
    r"^(?:(?P<user>[^@/:\s]+)@)?(?P<host>[^@/:\s\[\]]+|\[[0-9A-Fa-f:]+\]):(?P<path>.*)$"
)
_URL_FORM = re.compile(
    r"^ssh://(?:(?P<user>[^@/:\s]+)@)?(?P<host>[^@/:\s\[\]]+|\[[0-9A-Fa-f:]+\])"
    r"(?::(?P<port>\d+))?(?P<path>/.*)?$"
)


@dataclass(frozen=True)
class RemoteTarget:
    host: str
    path: str = "~"  # 远端工作区；相对路径与 ~ 都相对远端用户主目录
    user: str | None = None
    port: int | None = None

    @classmethod
    def parse(cls, spec: str) -> RemoteTarget:
        text = spec.strip()
        url = _URL_FORM.match(text)
        if url is not None:
            path = url.group("path") or "/~"
            # ssh://host/~/dir 表示主目录下的路径
            if path.startswith("/~"):
                path = path[1:]
            port = int(url.group("port")) if url.group("port") else None
            return cls(host=url.group("host"), path=path or "~", user=url.group("user"), port=port)
        scp = _SCP_FORM.match(text)
        if scp is None:
            raise ValueError(
                f"无法解析远程目标：{spec!r}（格式：user@host:/path 或 ssh://user@host:port/path）"
            )
        path = scp.group("path").strip() or "~"
        return cls(host=scp.group("host"), path=path, user=scp.group("user"))

    @property
    def destination(self) -> str:
        """传给 ssh 的目的地（不含端口）。"""
        host = self.host.strip("[]")
        return f"{self.user}@{host}" if self.user else host

    @property
    def remote_path(self) -> str:
        """交给远端 shell 的路径：~ 开头保留给远端展开，相对路径按主目录解释。"""
        if self.path.startswith(("/", "~")):
            return self.path
        return f"~/{self.path}"

    def display(self) -> str:
        port = f":{self.port}" if self.port else ""
        return (
            f"ssh://{self.destination}{port}{'' if self.path.startswith('/') else '/'}{self.path}"
        )
