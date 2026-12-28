import unittest

import torch
from torch import nn

from services.half_precision import HalfEmbedding, HalfLinear, shrink


class HalfPrecisionTests(unittest.TestCase):
    def test_scores_stay_the_same_and_weights_take_half(self):
        torch.manual_seed(1)
        model = nn.Sequential(nn.Embedding(50, 32), nn.Sequential(nn.Linear(32, 64), nn.GELU()), nn.Linear(64, 2)).eval()
        ids = torch.arange(50)
        with torch.no_grad():
            before = model(ids)
            shrink(model)
            after = model(ids)
        self.assertIsInstance(model[0], HalfEmbedding)
        self.assertIsInstance(model[1][0], HalfLinear)
        self.assertEqual(model[2].weight.dtype, torch.float16)
        self.assertEqual(after.dtype, torch.float32)
        self.assertTrue(torch.allclose(before, after, atol=5e-3))

    def test_layers_that_read_weights_directly_are_left_alone(self):
        model = nn.Sequential(nn.MultiheadAttention(8, 2, batch_first=True)).eval()
        shrink(model)
        x = torch.rand(1, 3, 8)
        self.assertEqual(model[0](x, x, x)[0].dtype, torch.float32)


if __name__ == "__main__":
    unittest.main()
