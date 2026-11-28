"""PyTorch device selection and per-thread HIP/CUDA binding."""


def default_device():
    import torch

    if not torch.cuda.is_available():
        return "cpu"
    best = max(range(torch.cuda.device_count()), key=lambda i: torch.cuda.get_device_properties(i).total_memory)
    return f"cuda:{best}"


def resolve_device(device):
    import torch

    target = torch.device("cpu" if device is None else device)
    if target.type == "cuda" and target.index is None and torch.cuda.is_available():
        target = torch.device("cuda", torch.cuda.current_device())
    return target


def bind_cuda_device(device):
    """Ensure the calling worker thread's active HIP/CUDA device matches the selected GPU."""
    import torch

    if device is not None and torch.cuda.is_available():
        target = torch.device(device)
        if target.type == "cuda":
            torch.cuda.set_device(target.index if target.index is not None else torch.cuda.current_device())
