"""Test package initialization; prohibit live provider generation in-suite."""

from .llm_test_safety import disable_external_llm

disable_external_llm()
