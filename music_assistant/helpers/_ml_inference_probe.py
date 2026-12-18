"""
Out-of-process probe that verifies the CPU can execute on-device ML inference.

Run as a short-lived subprocess by ``helpers.util.verify_cpu_supports_ml_inference()``; the
process exit code carries the verdict. Running the inference here, in a throwaway process,
means a CPU that faults on the vector instructions torch emits (common on virtual machines
that do not pass the host CPU through) crashes only this probe -- never the server.
"""

from __future__ import annotations

# Exit codes interpreted by the parent. A clean "no AVX2" rejection is distinct from a
# native crash (which the parent sees as a negative, signal-valued return code) and from
# any other exit (which the parent treats as inconclusive and lets through).
PROBE_CAPABLE = 0
PROBE_NO_AVX2 = 10


def run_probe() -> int:
    """Run representative inference kernels and return the verdict exit code."""
    import torch  # noqa: PLC0415

    if torch.backends.cpu.get_cpu_capability() in ("DEFAULT", "NO AVX"):
        return PROBE_NO_AVX2

    # Exercise the kernel families analysis uses (matmul, FFT, conv, linear, SDPA) on tiny tensors;
    # the cost is the torch import, not the math.
    torch.set_num_threads(1)
    with torch.inference_mode():
        matrix = torch.randn(64, 64)
        torch.mm(matrix, matrix)
        torch.stft(torch.randn(2048), n_fft=512, window=torch.hann_window(512), return_complex=True)
        conv = torch.nn.Conv1d(1, 4, kernel_size=8)
        conv(torch.randn(1, 1, 2048))
        linear = torch.nn.Linear(64, 64)
        linear(torch.randn(8, 64))
        qkv = torch.randn(1, 4, 32, 32)
        torch.nn.functional.scaled_dot_product_attention(qkv, qkv, qkv)
    return PROBE_CAPABLE


if __name__ == "__main__":
    raise SystemExit(run_probe())
