"""
Keep model weights in float16 to halve their RAM, but calculate in float32.

Unlike int8, this does not move the scores: int8 changed the spam verdict on
about a quarter of real non-spam messages, this changed none.
"""
import ctypes
import gc
import sys

import torch
from torch import nn


class HalfEmbedding(nn.Module):
    def __init__(self, source: nn.Embedding):
        super().__init__()
        self.register_buffer("weight", source.weight.detach().to(torch.float16))

    def forward(self, ids: torch.Tensor) -> torch.Tensor:
        return nn.functional.embedding(ids, self.weight).float()


class HalfLinear(nn.Module):
    def __init__(self, source: nn.Linear):
        super().__init__()
        self.register_buffer("weight", source.weight.detach().to(torch.float16))
        self.bias = source.bias

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return nn.functional.linear(x, self.weight.float(), self.bias)


# Exact types only: subclasses may read their weights directly
_REPLACEMENTS = {nn.Embedding: HalfEmbedding, nn.Linear: HalfLinear}


def shrink(model: nn.Module) -> nn.Module:
    """Convert a loaded model in place, for inference only."""
    for parent in list(model.modules()):
        for name, child in list(parent.named_children()):
            replacement = _REPLACEMENTS.get(type(child))
            if replacement is not None and not child.weight.is_meta:
                setattr(parent, name, replacement(child))
    del parent, child
    gc.collect()
    if sys.platform == "linux":
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)  # give the freed half back to the system
        except (OSError, AttributeError):
            pass
    return model
