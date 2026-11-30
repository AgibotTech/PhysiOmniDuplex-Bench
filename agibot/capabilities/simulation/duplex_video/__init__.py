"""把双工评测的用户轨/模型轨渲染成 mp4（skill: duplex_video）。"""

from agibot.capabilities.simulation.duplex_video.render import DuplexVideoTask, parse_markers, render

__all__ = ["DuplexVideoTask", "parse_markers", "render"]
