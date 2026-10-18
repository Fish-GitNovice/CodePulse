"""Public pure reducer; stream_contract keeps old saved event replay compatible."""
from ..stream_contract import Block, State, initialState, reduce

__all__ = ['Block', 'State', 'initialState', 'reduce']
