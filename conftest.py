"""
Pytest configuration — ensures the project root is on sys.path.
This allows `from config.settings import ...` and `from src.core import ...`
to resolve correctly when running pytest from the project root.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
