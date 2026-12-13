"""Limits for a fresh Linux worker container and its host-side pipe."""

from dataclasses import dataclass
from math import isfinite
from pathlib import Path

# Docker 24 default profile (moby v24.0.6, Apache-2.0). Passed explicitly because some daemons,
# notably Docker Desktop, run with seccomp=unconfined; the worker verifies Seccomp: 2 itself.
SECCOMP_PROFILE = Path(__file__).with_name("seccomp-default.json")


@dataclass(frozen=True)
class ResourceLimits:
    timeout_seconds: float = 12.0
    docker_timeout_seconds: float = 15.0
    cpus: float = 1.0
    memory_bytes: int = 256 * 1024 * 1024
    tmpfs_bytes: int = 32 * 1024 * 1024
    address_space_bytes: int = 192 * 1024 * 1024
    file_bytes: int = 8 * 1024 * 1024
    open_files: int = 64
    pids: int = 32
    max_message_bytes: int = 1024 * 1024
    max_snapshot_bytes: int = 32 * 1024 * 1024
    max_snapshot_files: int = 10_000

    def __post_init__(self) -> None:
        time_and_cpu = (self.timeout_seconds, self.docker_timeout_seconds, self.cpus)
        if any(not isfinite(value) or value <= 0 for value in time_and_cpu):
            raise ValueError("Docker timeouts and CPU limit must be positive and finite")
        integer_limits = (
            self.memory_bytes, self.tmpfs_bytes, self.address_space_bytes, self.file_bytes,
            self.open_files, self.pids, self.max_message_bytes, self.max_snapshot_bytes,
            self.max_snapshot_files,
        )
        if any(type(value) is not int or value <= 0 for value in integer_limits):
            raise ValueError("Worker size and count limits must be positive integers")

    def docker_flags(self) -> tuple[str, ...]:
        return (
            "--network", "none",
            "--ipc", "none",
            "--init=false",
            "--user", "65534:65534",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--security-opt", f"seccomp={SECCOMP_PROFILE}",  # enforcement is re-checked at worker startup
            "--read-only",
            "--tmpfs", f"/tmp:rw,noexec,nosuid,nodev,size={self.tmpfs_bytes},mode=1777",
            "--workdir", "/tmp",
            "--cpus", str(self.cpus),
            "--memory", str(self.memory_bytes),
            "--memory-swap", str(self.memory_bytes),
            "--pids-limit", str(self.pids),
            "--ulimit", "core=0:0",
            "--ulimit", f"fsize={self.file_bytes}:{self.file_bytes}",
            "--ulimit", f"nofile={self.open_files}:{self.open_files}",
            "--log-driver", "none",
            "--interactive",
        )
