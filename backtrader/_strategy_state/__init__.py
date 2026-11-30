"""Local strategy identity, sequence and shared state primitives."""

from typing import Protocol


class StrategyStatePort(Protocol):
    def sequence_for(self, strategy_dir: str): ...
    def close(self) -> None: ...


class LocalStrategyState:
    """Default per-broker state port for a local strategy directory."""

    def sequence_for(self, strategy_dir: str):
        from .atomic import LiveStateNotInitialized
        from .identity import initialize_identity, load_identity
        from .sequence import SequenceAllocator

        if not strategy_dir:
            return None
        try:
            identity = load_identity(strategy_dir)
        except LiveStateNotInitialized:
            identity = initialize_identity(strategy_dir)
        allocator = SequenceAllocator(strategy_dir, identity.strategy_uuid)
        allocator.restore_ref_basis()
        return allocator

    def close(self) -> None:
        pass
