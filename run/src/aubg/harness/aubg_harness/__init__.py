"""AUBG Harness (``aubg play --harness-style aubg``).

Unlike the sample harness, which tells the model only the rules, AUBG Harness also gives
it advice on how to play (``prompt.py``) and lessons learned from earlier matches
(``lessons.md``), tools to look back at what an act showed and sounded like (``look.py``),
notes, and a conversation that is summed up when it grows too long (``loop.py``).
"""

from aubg.harness.aubg_harness.prompt import HARNESS_NAME, VERSION

__all__ = ["HARNESS_NAME", "VERSION"]
