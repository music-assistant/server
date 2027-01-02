"""
The server's one source of visualizer data, reachable as `mass.streams.visualizer`.

It turns the audio a player plays into frames that carry the moment they are heard. See
README.md for how it works, and for the WebSocket through which browsers and apps get them.
"""

from .messages import (
    VisualizerColors,
    VisualizerFrame,
    VisualizerMessage,
    VisualizerReset,
    VisualizerTrack,
    VisualizerType,
)
from .relay import VisualizerRelay
from .tap import VisualizerSource

__all__ = (
    "VisualizerColors",
    "VisualizerFrame",
    "VisualizerMessage",
    "VisualizerRelay",
    "VisualizerReset",
    "VisualizerSource",
    "VisualizerTrack",
    "VisualizerType",
)
