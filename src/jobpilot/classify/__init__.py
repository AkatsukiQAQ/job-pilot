"""Email classification: deterministic sender/URL rules, then phrase scoring.

Step 2a ships these two tiers only. Anything the rules cannot decide confidently goes to the
review queue for a human verdict instead of to a model; ``EmailClassificationCreate`` is the
seam a later LLM tier would fill (decision D37).
"""

__all__: list[str] = []
