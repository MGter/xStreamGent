"""远程目标：``user@host:/path``、``user@host:~/dir``、``ssh://user@host:2222/path``。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

_SCP_FORM = re.compile(
    r"^(?:(?P<user>[^@/:\s]+)@)?(?P<host>[^@/:\s\[\]]+|\[[0-9A-Fa-f:]+\]):(?P<path>.*)$"
)
_WINDOWS_ABS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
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

    def __post_init__(self) -> None:
        # 以 - 开头的目的地会被 ssh 当成选项（如 -oProxyCommand=…）
        if self.destination.startswith("-"):
            raise ValueError(f"主机或账号不合法：{self.destination!r}")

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

    @classmethod
    def parse_login(cls, spec: str) -> RemoteTarget:
        """同 parse，但允许只写 ``user@host``（工作区留空即主目录，连上后再选）。"""
        text = spec.strip()
        return cls.parse(text if ":" in text else f"{text}:")

    @classmethod
    def from_form(cls, *, host: str, user: str, port: str, path: str) -> RemoteTarget:
        """由连接表单的几个输入框得到目标；填写有误时抛带说明的 ValueError。"""
        host, user, port = host.strip(), user.strip(), port.strip()
        if "@" in host and not user:  # 主机框里直接写了 user@host
            user, _, host = host.rpartition("@")
        for label, value in (("主机", host), ("账号", user)):
            if not value:
                raise ValueError(f"请填写{label}")
            if any(char.isspace() or char in "@/" for char in value):
                raise ValueError(f"{label}不合法：{value}")
        if port and not (port.isascii() and port.isdigit() and 0 < int(port) < 65536):
            raise ValueError("端口应为 1-65535 的数字")
        return cls(host=host, user=user, port=int(port) if port else None, path=path.strip() or "~")

    @classmethod
    def at(cls, origin: str, path: str) -> RemoteTarget:
        """由会话记录的机器标识（origin）和工作区目录还原目标。"""
        return replace(cls.parse(origin), path=path)

    @property
    def origin(self) -> str:
        """机器标识（不含工作区路径）：``ssh://user@host[:port]``。"""
        return f"ssh://{self.destination}{f':{self.port}' if self.port else ''}"

    @property
    def destination(self) -> str:
        """传给 ssh 的目的地（不含端口）。"""
        host = self.host.strip("[]")
        return f"{self.user}@{host}" if self.user else host

    @property
    def remote_path(self) -> str:
        """交给远端 shell 的路径：~ 开头保留给远端展开，相对路径按主目录解释。"""
        if self.path.startswith(("/", "~")) or _WINDOWS_ABS_PATH.match(self.path):
            return self.path
        return f"~/{self.path}"

    def display(self) -> str:
        port = f":{self.port}" if self.port else ""
        return (
            f"ssh://{self.destination}{port}{'' if self.path.startswith('/') else '/'}{self.path}"
        )
